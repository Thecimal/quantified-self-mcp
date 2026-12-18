#!/usr/bin/env python3
"""Reproducible latency + correctness benchmark for the read_health_data MCP tool.

What this measures
------------------
The wall-clock round trip of one `tools/call read_health_data` request made by a
real MCP client (fastmcp.Client) to this repository's server.py running as a
separate process over the stdio transport -- the transport local desktop MCP
clients use. Each measured interval covers: JSON-RPC request
serialization, the write to the server's stdin pipe, the server's request
dispatch, argument validation, middleware, the tool body (database bootstrap
check, read-only connection, the SQLite query, building the pydantic result),
result serialization, the read from the server's stdout pipe, and parsing the
reply into an mcp.types.CallToolResult. It uses Client.call_tool_mcp, so
fastmcp's optional client-side hydration of `result.data` is not included.

It does NOT measure LLM inference, prompt construction, or any model/tool
routing: there is no model anywhere in this benchmark. "LLM end-to-end
latency" is therefore out of scope and is never reported.

Three latencies are reported, and kept separate on purpose:

1. MCP tool latency (headline): client-observed round trip over stdio, as
   above, with the server in its default configuration (telemetry sink off).
2. Server-side handler time: a second, separate server session with the
   project's own QS_TOOL_TELEMETRY_PATH sink enabled. ToolTelemetryMiddleware
   (telemetry.py) times each call inside the server, around FastMCP's
   on_call_tool chain, so it excludes the stdio transport and JSON-RPC
   framing. The sink appends to a file on every call, so this session's round
   trips are reported separately and never mixed into (1).
3. SQLite execution time: the independent ground-truth query, run in this
   process against the same file. A lower bound for the database part of a
   call, not the server's own code path.

Correctness
-----------
Every successful response (warm-up and measured, both sessions) is compared
with an independent, read-only SQLite query over the same date range
(daily_metrics, opened with mode=ro). Only serialization differences are
normalized: an int and a float with the same numeric value are equal (SQLite
stores REAL; the tool's schema declares some metrics int). Nothing else is: a
rounded value, a null where the database has a value, a value where it has
none, a missing or extra date, a date outside the requested range, or a field
absent from a row is a failure.

Isolation
---------
The database is a fresh file in a new temporary directory, seeded by running
`init_db.py --demo --db-path <tmp>` (the existing demo mechanism: seed 42, the
60 days ending yesterday). Each subprocess gets an explicit environment with
HEALTH_DB_PATH pointing at that file; HEALTH_PRIVATE_FIELDS,
HEALTH_DB_PASSPHRASE, QS_TOOL_TELEMETRY_PATH, PORT and FASTMCP_HOST from the
calling shell are not passed through. Default personal database locations are
only stat()-ed (never opened) before and after, to show they did not change.
The temporary directory is deleted afterwards.

The demo's values are deterministic (seeded); its calendar dates are relative
to the day it runs. The report therefore includes a date-independent SHA-256
fingerprint of the seeded dataset and checks the seeded rows against the
generator (sample_data/generate_sample_data.generate_rows) directly.

Usage:
    python scripts/benchmark_retrieval.py
    python scripts/benchmark_retrieval.py --warmup 10 --iterations 100 --output-dir eval/benchmarks/retrieval

Writes retrieval_benchmark.json and retrieval_benchmark.md to --output-dir.
Exits 0 only when every call succeeded and every check passed; the reports
are written either way.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import math
import os
import platform
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = REPO_ROOT / "eval" / "benchmarks" / "retrieval"
JSON_REPORT_NAME = "retrieval_benchmark.json"
MARKDOWN_REPORT_NAME = "retrieval_benchmark.md"
REPORT_SCHEMA_VERSION = 1

TOOL_NAME = "read_health_data"
WINDOW_DAYS = 30
DEFAULT_WARMUP = 10
DEFAULT_ITERATIONS = 100
DEFAULT_CALL_TIMEOUT_S = 30.0
DEFAULT_STARTUP_TIMEOUT_S = 60.0

# What init_db.py --demo passes to generate_rows (see its main()). Mirrored here only to
# re-derive the expected fixture: if --demo changes, the fixture check fails loudly.
DEMO_SEED = 42
DEMO_DAYS = 60

# Subprocesses get only these from the calling environment, plus HEALTH_DB_PATH, so nothing
# that changes what the server returns or where it writes leaks in from the shell.
_PASSTHROUGH_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")
TELEMETRY_PATH_ENV = "QS_TOOL_TELEMETRY_PATH"  # telemetry.py

PERCENTILE_METHOD = "linear interpolation between closest ranks (Hyndman & Fan type 7, numpy's default)"
_GROUND_TRUTH_SQL = "SELECT date, metric, value FROM daily_metrics WHERE date >= ? AND date <= ? ORDER BY date, metric"


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


def percentile(values: Iterable[float], pct: float) -> float:
    """The pct-th percentile (0-100) of values, by linear interpolation between
    closest ranks: rank = (n - 1) * pct / 100 over the sorted values. Same as
    numpy.percentile's default and statistics.quantiles(method="inclusive")."""
    if isinstance(pct, bool) or math.isnan(pct) or not 0 <= pct <= 100:
        raise ValueError(f"percentile must be within [0, 100], got {pct!r}")
    ordered = sorted(float(v) for v in values)
    if not ordered:
        raise ValueError("percentile of an empty sequence")
    if any(math.isnan(v) for v in ordered):
        raise ValueError("percentile input contains NaN")
    rank = (len(ordered) - 1) * pct / 100
    lower = math.floor(rank)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower)


def summarize_latencies(values_ms: Sequence[float]) -> dict[str, Any]:
    """n, min, max, mean, median, p95 and sample standard deviation, in ms,
    rounded to the microsecond. An empty input gives n=0 and nulls."""
    n = len(values_ms)
    if n == 0:
        return {
            "n": 0,
            "min_ms": None,
            "max_ms": None,
            "mean_ms": None,
            "median_ms": None,
            "p95_ms": None,
            "stdev_ms": None,
        }
    return {
        "n": n,
        "min_ms": round(min(values_ms), 3),
        "max_ms": round(max(values_ms), 3),
        "mean_ms": round(statistics.fmean(values_ms), 3),
        "median_ms": round(percentile(values_ms, 50), 3),
        "p95_ms": round(percentile(values_ms, 95), 3),
        "stdev_ms": round(statistics.stdev(values_ms), 3) if n > 1 else None,
    }


# ---------------------------------------------------------------------------
# Correctness comparison
# ---------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def values_equal(expected: Any, actual: Any) -> bool:
    """Equality after normalizing serialization only: int 7 == float 7.0. None only
    equals None, a bool never equals a number, and there is no tolerance or rounding."""
    if expected is None or actual is None:
        return expected is None and actual is None
    if _is_number(expected) and _is_number(actual):
        return float(expected) == float(actual)
    return type(expected) is type(actual) and expected == actual


def pivot_ground_truth(narrow_rows: Iterable[tuple[str, str, float]]) -> dict[str, dict[str, float]]:
    """(date, metric, value) rows -> {date: {metric: value}}. Raises on a duplicate
    (date, metric), which daily_metrics' primary key should make impossible."""
    pivot: dict[str, dict[str, float]] = {}
    for day, metric, value in narrow_rows:
        bucket = pivot.setdefault(day, {})
        if metric in bucket:
            raise ValueError(f"duplicate ground-truth value for {day} {metric}")
        bucket[metric] = value
    return pivot


def compare_rows(
    response_rows: Sequence[Any],
    truth: dict[str, dict[str, float]],
    start: str,
    end: str,
    metrics: Sequence[str],
) -> dict[str, Any]:
    """Compare read_health_data's rows with the ground-truth pivot for [start, end].

    truth holds only dates inside the range (it comes from a query bounded by
    it). Every metric in `metrics` is checked on every ground-truth date: a
    metric the database has no value for on that date must come back null.
    Response dates with no ground truth are unexpected records (and, outside
    the range, also out-of-range inclusions); ground-truth dates absent from
    the response are missing records."""
    response_by_date: dict[str, dict[str, Any]] = {}
    duplicate_dates: list[str] = []
    malformed_rows = 0
    for row in response_rows:
        day = row.get("date") if isinstance(row, dict) else None
        if not isinstance(day, str):
            malformed_rows += 1
            continue
        if day in response_by_date:
            duplicate_dates.append(day)
            continue
        response_by_date[day] = row

    expected_dates = sorted(truth)
    returned_dates = sorted(response_by_date)
    missing = [d for d in expected_dates if d not in response_by_date]
    unexpected = [d for d in returned_dates if d not in truth]
    out_of_range = [d for d in returned_dates if not start <= d <= end]

    mismatches: list[dict[str, Any]] = []
    per_metric = {
        m: {"compared": 0, "matched": 0, "expected_values": 0, "expected_nulls": 0, "nulls_matched": 0} for m in metrics
    }
    exact_rows = 0
    for day in expected_dates:
        row = response_by_date.get(day)
        if row is None:
            continue
        row_ok = True
        for metric in metrics:
            expected = truth[day].get(metric)
            stats = per_metric[metric]
            stats["compared"] += 1
            stats["expected_nulls" if expected is None else "expected_values"] += 1
            actual = row.get(metric)
            if metric not in row:
                kind = "field_absent"
            elif values_equal(expected, actual):
                stats["matched"] += 1
                if expected is None:
                    stats["nulls_matched"] += 1
                continue
            elif expected is None:
                kind = "expected_null_got_value"
            elif actual is None:
                kind = "expected_value_got_null"
            else:
                kind = "value_differs"
            row_ok = False
            mismatches.append({"date": day, "metric": metric, "expected": expected, "actual": actual, "kind": kind})
        # A field that is neither "date" nor a compared metric is reported, not ignored.
        for extra in sorted(set(row) - {"date", *metrics}):
            row_ok = False
            mismatches.append(
                {"date": day, "metric": extra, "expected": None, "actual": row[extra], "kind": "unexpected_field"}
            )
        if row_ok:
            exact_rows += 1

    passed = not (missing or unexpected or out_of_range or duplicate_dates or mismatches or malformed_rows)
    return {
        "passed": passed,
        "record_counts": {"expected": len(expected_dates), "returned": len(response_rows)},
        "exact_matches": exact_rows,
        "missing_records": missing,
        "unexpected_records": unexpected,
        "out_of_range_dates": out_of_range,
        "duplicate_dates": duplicate_dates,
        "malformed_rows": malformed_rows,
        "value_mismatches": mismatches,
        "per_metric": per_metric,
    }


def choose_window(first_day: date, last_day: date, days: int = WINDOW_DAYS) -> tuple[date, date]:
    """A `days`-long window centred in [first_day, last_day] that leaves at least one
    day of data outside each end, so a date-range leak at either boundary shows."""
    span = (last_day - first_day).days + 1
    if span < days + 2:
        raise ValueError(f"dataset spans {span} day(s); need at least {days + 2} for a {days}-day interior window")
    start = first_day + timedelta(days=(span - days) // 2)
    return start, start + timedelta(days=days - 1)


# ---------------------------------------------------------------------------
# Environment and dataset facts
# ---------------------------------------------------------------------------


def _run(cmd: Sequence[str]) -> str | None:
    try:
        result = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip()


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _cpu_model() -> str | None:
    for line in (_read_text(Path("/proc/cpuinfo")) or "").splitlines():
        if line.lower().startswith(("model name", "hardware", "cpu model")):
            return line.split(":", 1)[1].strip()
    if sys.platform == "darwin":
        return _run(["sysctl", "-n", "machdep.cpu.brand_string"])
    return platform.processor() or None


def _ram_bytes() -> int | None:
    try:
        return int(os.sysconf("SC_PAGE_SIZE")) * int(os.sysconf("SC_PHYS_PAGES"))
    except (AttributeError, ValueError, OSError):
        return None


def _os_pretty_name() -> str | None:
    for line in (_read_text(Path("/etc/os-release")) or "").splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip().strip('"')
    return None


def _dist_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _source_version() -> str | None:
    """Version from the checkout's pyproject.toml (no tomllib: that is 3.11+)."""
    match = re.search(r'^version\s*=\s*"([^"]+)"', _read_text(REPO_ROOT / "pyproject.toml") or "", re.MULTILINE)
    return match.group(1) if match else None


def collect_environment() -> dict[str, Any]:
    import fastmcp

    loadavg: list[float] | None
    try:
        loadavg = [round(x, 2) for x in os.getloadavg()]
    except (AttributeError, OSError):
        loadavg = None
    # The reports this script writes are tracked files; a previous run's output is not a code change.
    tracked_changes = _run(
        [
            "git",
            "status",
            "--porcelain",
            "--untracked-files=no",
            "--",
            ".",
            f":(exclude,glob)**/{JSON_REPORT_NAME}",
            f":(exclude,glob)**/{MARKDOWN_REPORT_NAME}",
        ]
    )
    ram = _ram_bytes()
    clock = time.get_clock_info("perf_counter")
    return {
        "hardware": {
            "cpu_model": _cpu_model(),
            "logical_cores": os.cpu_count(),
            "ram_bytes": ram,
            "ram_gib": round(ram / 2**30, 2) if ram else None,
            "machine": platform.machine(),
            "cpu0_scaling_governor": _read_text(Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")),
            "load_average_at_start": loadavg,
        },
        "software": {
            "os": platform.system(),
            "os_pretty_name": _os_pretty_name(),
            "kernel": platform.release(),
            "python_version": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "sqlite_version": sqlite3.sqlite_version,
            "sqlite_version_note": "Library linked into this interpreter; the server subprocess runs on the same one.",
            "fastmcp_version": fastmcp.__version__,
            "mcp_version": _dist_version("mcp"),
            "pydantic_version": _dist_version("pydantic"),
        },
        "project": {
            "package_version": _source_version(),
            "git_commit": _run(["git", "rev-parse", "HEAD"]),
            "git_branch": _run(["git", "rev-parse", "--abbrev-ref", "HEAD"]),
            "git_tracked_changes": bool(tracked_changes) if tracked_changes is not None else None,
        },
        "clock": {
            "function": "time.perf_counter_ns",
            "implementation": clock.implementation,
            "monotonic": clock.monotonic,
            "resolution_s": clock.resolution,
        },
    }


def _personal_db_candidates() -> list[Path]:
    """Where a personal database lives by default (logic.default_data_dir), worked
    out without importing server.py or init_db.py, plus HEALTH_DB_PATH from this
    shell. Only ever stat()-ed."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    candidates = [REPO_ROOT / "data" / "health.db", base / "quantified-self-mcp" / "health.db"]
    if os.environ.get("HEALTH_DB_PATH"):
        candidates.append(Path(os.environ["HEALTH_DB_PATH"]).expanduser())
    return [p.resolve() for p in candidates]


def _stat_snapshot(paths: Sequence[Path]) -> dict[str, tuple[int, int] | None]:
    snapshot: dict[str, tuple[int, int] | None] = {}
    for path in paths:
        for suffix in ("", "-wal", "-shm", "-journal"):
            target = Path(str(path) + suffix)
            try:
                st = target.stat()
            except FileNotFoundError:
                snapshot[str(target)] = None
            else:
                snapshot[str(target)] = (st.st_size, st.st_mtime_ns)
    return snapshot


def _file_sizes(db_path: Path) -> dict[str, int | None]:
    sizes: dict[str, int | None] = {}
    for label, suffix in (("db_bytes", ""), ("wal_bytes", "-wal"), ("shm_bytes", "-shm")):
        target = Path(str(db_path) + suffix)
        sizes[label] = target.stat().st_size if target.exists() else None
    return sizes


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)


def collect_dataset_facts(db_path: Path) -> dict[str, Any]:
    conn = _connect_readonly(db_path)
    try:
        measurements = conn.execute("SELECT COUNT(*) FROM measurements").fetchone()[0]
        daily_rows = conn.execute("SELECT COUNT(*) FROM daily_metrics").fetchone()[0]
        first, last, distinct = conn.execute(
            "SELECT MIN(date), MAX(date), COUNT(DISTINCT date) FROM daily_metrics"
        ).fetchone()
        per_metric = dict(conn.execute("SELECT metric, COUNT(*) FROM daily_metrics GROUP BY metric ORDER BY metric"))
        m_first, m_last = conn.execute("SELECT MIN(date(timestamp)), MAX(date(timestamp)) FROM measurements").fetchone()
        imports = [
            {"importer": r[0], "status": r[1], "rows_loaded": r[2], "measurements_written": r[3]}
            for r in conn.execute("SELECT importer, status, rows_loaded, measurements_written FROM imports ORDER BY id")
        ]
    finally:
        conn.close()
    if first is None:
        raise RuntimeError("the seeded database has no daily_metrics rows")
    return {
        "measurements_rows": measurements,
        "daily_metrics_rows": daily_rows,
        "daily_metrics_rows_per_metric": per_metric,
        "date_range": {
            "first": first,
            "last": last,
            "distinct_dates": distinct,
            "calendar_days": (date.fromisoformat(last) - date.fromisoformat(first)).days + 1,
        },
        "measurement_date_range": {"first": m_first, "last": m_last},
        "imports": imports,
    }


def check_fixture(db_path: Path, first_day: date) -> dict[str, Any]:
    """Compare every daily_metrics value with generate_rows(DEMO_SEED, DEMO_DAYS,
    first_day), and fingerprint the dataset by day index rather than calendar
    date, so the hash is the same whichever day the benchmark runs."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from sample_data.generate_sample_data import generate_rows

    expected: dict[tuple[str, str], Any] = {}
    for row in generate_rows(seed=DEMO_SEED, days=DEMO_DAYS, start_date=first_day):
        for metric, value in row.items():
            if metric != "date":
                expected[(row["date"].isoformat(), metric)] = value
    conn = _connect_readonly(db_path)
    try:
        stored = {(d, m): v for d, m, v in conn.execute("SELECT date, metric, value FROM daily_metrics")}
    finally:
        conn.close()

    missing = sorted(k for k in expected if k not in stored)
    extra = sorted(k for k in stored if k not in expected)
    differing = sorted(k for k in expected if k in stored and not values_equal(expected[k], stored[k]))
    canonical = sorted([(date.fromisoformat(d) - first_day).days, m, float(v)] for (d, m), v in stored.items())
    fingerprint = hashlib.sha256(json.dumps(canonical, separators=(",", ":")).encode()).hexdigest()
    return {
        "generator": "sample_data.generate_sample_data.generate_rows",
        "seed": DEMO_SEED,
        "days": DEMO_DAYS,
        "first_day": first_day.isoformat(),
        "expected_values": len(expected),
        "stored_values": len(stored),
        "missing_from_db": [list(k) for k in missing[:20]],
        "unexpected_in_db": [list(k) for k in extra[:20]],
        "differing_values": [list(k) for k in differing[:20]],
        "matches_generator": not (missing or extra or differing),
        "dataset_sha256_by_day_index": fingerprint,
    }


def ground_truth(db_path: Path, start: str, end: str) -> dict[str, dict[str, float]]:
    """The independent reference: a plain read-only query over daily_metrics, not
    logic.daily_metrics_wide (part of the code under test)."""
    conn = _connect_readonly(db_path)
    try:
        rows = conn.execute(_GROUND_TRUTH_SQL, (start, end)).fetchall()
    finally:
        conn.close()
    return pivot_ground_truth(rows)


def time_sqlite_query(db_path: Path, start: str, end: str, warmup: int, iterations: int) -> dict[str, Any]:
    """Time the ground-truth query in this process: execute + fetchall on an open
    read-only connection, and separately connect + execute + fetchall + close."""
    query_only: list[float] = []
    with_connect: list[float] = []
    conn = _connect_readonly(db_path)
    try:
        for i in range(warmup + iterations):
            t0 = time.perf_counter_ns()
            conn.execute(_GROUND_TRUTH_SQL, (start, end)).fetchall()
            elapsed = (time.perf_counter_ns() - t0) / 1e6
            if i >= warmup:
                query_only.append(elapsed)
    finally:
        conn.close()
    for i in range(warmup + iterations):
        t0 = time.perf_counter_ns()
        fresh = _connect_readonly(db_path)
        fresh.execute(_GROUND_TRUTH_SQL, (start, end)).fetchall()
        fresh.close()
        elapsed = (time.perf_counter_ns() - t0) / 1e6
        if i >= warmup:
            with_connect.append(elapsed)
    return {
        "sql": _GROUND_TRUTH_SQL,
        "query_only": summarize_latencies(query_only),
        "connect_query_close": summarize_latencies(with_connect),
    }


# ---------------------------------------------------------------------------
# MCP session
# ---------------------------------------------------------------------------


def _field(obj: Any, snake: str, camel: str) -> Any:
    """mcp 2.x names model fields in snake_case, mcp 1.x (fastmcp 4.1 on Python 3.10) in camelCase."""
    return getattr(obj, snake) if hasattr(obj, snake) else getattr(obj, camel, None)


def build_server_env(db_path: Path, telemetry_path: Path | None) -> dict[str, str]:
    env = {k: os.environ[k] for k in _PASSTHROUGH_ENV if k in os.environ}
    env["HEALTH_DB_PATH"] = str(db_path)
    env["PYTHONUNBUFFERED"] = "1"
    if telemetry_path is not None:
        env[TELEMETRY_PATH_ENV] = str(telemetry_path)
    return env


def _classify_exception(exc: BaseException) -> str:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or "timed out" in str(exc).lower():
        return "timeout"
    return "exception"


async def _timed_call(client: Any, arguments: dict[str, str], timeout_s: float) -> dict[str, Any]:
    """One tools/call. The clock covers only the request/response; checking the
    response happens later, outside the timed interval."""
    response: Any = None
    status = "ok"
    error: str | None = None
    t0 = time.perf_counter_ns()
    try:
        # A hard outer guard on top of the request timeout, so a wedged transport still ends.
        response = await asyncio.wait_for(
            client.call_tool_mcp(TOOL_NAME, arguments, timeout=timeout_s), timeout=timeout_s + 5
        )
    except Exception as exc:
        status = _classify_exception(exc)
        error = f"{type(exc).__name__}: {exc}"[:300]
    elapsed_ms = (time.perf_counter_ns() - t0) / 1e6
    if response is not None and _field(response, "is_error", "isError"):
        status = "tool_error"
        content = _field(response, "content", "content") or []
        error = (getattr(content[0], "text", "") if content else "")[:300]
    return {"status": status, "latency_ms": elapsed_ms, "error": error, "response": response}


async def run_session(
    db_path: Path,
    start: str,
    end: str,
    warmup: int,
    iterations: int,
    call_timeout_s: float,
    startup_timeout_s: float,
    stderr_path: Path,
    telemetry_path: Path | None = None,
) -> dict[str, Any]:
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    transport = StdioTransport(
        command=sys.executable,
        args=[str(REPO_ROOT / "server.py")],
        env=build_server_env(db_path, telemetry_path),
        cwd=str(REPO_ROOT),
        keep_alive=False,
        log_file=stderr_path,
    )
    client = Client(transport, timeout=call_timeout_s, init_timeout=startup_timeout_s)
    arguments = {"start_date": start, "end_date": end}
    session: dict[str, Any] = {"arguments": arguments, "warmup_calls": [], "measured_calls": []}

    t_spawn = time.perf_counter_ns()
    async with client:
        t_ready = time.perf_counter_ns()
        # fastmcp >= 4.2 exposes these era-neutrally (a modern-protocol session has no InitializeResult);
        # older releases only have initialize_result.
        init = getattr(client, "initialize_result", None)
        server_info = getattr(client, "server_info", None)
        if server_info is None and init is not None:
            server_info = _field(init, "server_info", "serverInfo")
        protocol_version = getattr(client, "protocol_version", None)
        if protocol_version is None and init is not None:
            protocol_version = _field(init, "protocol_version", "protocolVersion")
        session["server_info"] = {
            "name": getattr(server_info, "name", None),
            "version": getattr(server_info, "version", None),
            "protocol_version": protocol_version,
        }
        t_list = time.perf_counter_ns()
        tools = await client.list_tools()
        list_tools_ms = (time.perf_counter_ns() - t_list) / 1e6
        tool = next((t for t in tools if t.name == TOOL_NAME), None)
        annotations = getattr(tool, "annotations", None)
        session["tool"] = {
            "listed": tool is not None,
            "read_only_hint": _field(annotations, "read_only_hint", "readOnlyHint") if annotations else None,
            "tools_listed": len(tools),
        }
        for phase, count in (("warmup_calls", warmup), ("measured_calls", iterations)):
            for i in range(count):
                call = await _timed_call(client, arguments, call_timeout_s)
                call["index"] = i
                session[phase].append(call)
        t_close = time.perf_counter_ns()
    t_closed = time.perf_counter_ns()

    session["startup"] = {
        "spawn_to_initialized_ms": round((t_ready - t_spawn) / 1e6, 3),
        "first_list_tools_ms": round(list_tools_ms, 3),
        "shutdown_ms": round((t_closed - t_close) / 1e6, 3),
    }
    stderr_lines = (_read_text(stderr_path) or "").splitlines()
    session["server_stderr"] = {
        "lines": len(stderr_lines),
        "warning_lines": sum(1 for line in stderr_lines if "[WARNING]" in line),
        "error_lines": sum(1 for line in stderr_lines if "[ERROR]" in line or "Traceback" in line),
    }
    if telemetry_path is not None:
        records = [json.loads(line) for line in (_read_text(telemetry_path) or "").splitlines() if line.strip()]
        session["telemetry_records"] = [r for r in records if r.get("tool") == TOOL_NAME]
    return session


# ---------------------------------------------------------------------------
# Evaluating a session
# ---------------------------------------------------------------------------


def evaluate_response(
    response: Any, truth: dict[str, dict[str, float]], start: str, end: str, metrics: Sequence[str]
) -> dict[str, Any]:
    """compare_rows on the response's rows, plus checks on the rest of the result:
    the range it echoes, truncation, days_with_data, and that the text content is
    the same JSON as the structured content."""
    structured = _field(response, "structured_content", "structuredContent")
    if not isinstance(structured, dict) or not isinstance(structured.get("rows"), list):
        return {"passed": False, "error": "response has no structured content with a rows list"}
    content = _field(response, "content", "content") or []
    text_payload: Any = None
    if content and getattr(content[0], "text", None) is not None:
        try:
            text_payload = json.loads(content[0].text)
        except ValueError:
            text_payload = None
    comparison = compare_rows(structured["rows"], truth, start, end, metrics)
    summary = structured.get("summary") or {}
    envelope = {
        "range_echoes_request": structured.get("range") == {"start_date": start, "end_date": end},
        "not_truncated": structured.get("truncated") is False,
        "summary_days_with_data_matches": summary.get("days_with_data") == len(truth),
        "text_content_equals_structured_content": text_payload == structured,
    }
    comparison["envelope_checks"] = envelope
    comparison["passed"] = comparison["passed"] and all(envelope.values())
    return comparison


def metrics_to_compare(truth: dict[str, dict[str, float]], response: Any) -> list[str]:
    """Every metric the database has in range, plus every metric field the tool's
    rows carry (each of which must then be null where the database has no value)."""
    metrics = {m for values in truth.values() for m in values}
    structured = _field(response, "structured_content", "structuredContent") if response is not None else None
    if isinstance(structured, dict):
        for row in structured.get("rows") or []:
            if isinstance(row, dict):
                metrics.update(k for k in row if k != "date")
    return sorted(metrics)


def evaluate_session(
    session: dict[str, Any], truth: dict[str, dict[str, float]], start: str, end: str
) -> dict[str, Any]:
    calls = session["warmup_calls"] + session["measured_calls"]
    first_ok = next((c["response"] for c in calls if c["status"] == "ok"), None)
    metrics = metrics_to_compare(truth, first_ok)
    detailed: dict[str, Any] | None = None
    failing: list[dict[str, Any]] = []
    for phase in ("warmup_calls", "measured_calls"):
        for call in session[phase]:
            if call["status"] != "ok":
                call["matches_ground_truth"] = None
                continue
            result = evaluate_response(call["response"], truth, start, end, metrics)
            call["matches_ground_truth"] = result["passed"]
            if phase == "measured_calls" and detailed is None:
                detailed = result
            if not result["passed"] and len(failing) < 5:
                failing.append({"phase": phase, "index": call["index"], **result})
    measured = session["measured_calls"]
    status_counts: dict[str, int] = {}
    for call in measured:
        status_counts[call["status"]] = status_counts.get(call["status"], 0) + 1
    return {
        "metrics_compared": metrics,
        "detailed_comparison": detailed,
        "failing_comparisons": failing,
        "responses_checked": sum(1 for c in calls if c["matches_ground_truth"] is not None),
        "responses_matching_ground_truth": sum(1 for c in calls if c["matches_ground_truth"] is True),
        "measured_status_counts": status_counts,
        "latency_successful_calls": summarize_latencies([c["latency_ms"] for c in measured if c["status"] == "ok"]),
        "latency_all_measured_attempts": summarize_latencies([c["latency_ms"] for c in measured]),
        "latency_warmup_calls": summarize_latencies([c["latency_ms"] for c in session["warmup_calls"]]),
    }


def _serializable_calls(calls: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "index": c["index"],
            "status": c["status"],
            "latency_ms": round(c["latency_ms"], 3),
            "matches_ground_truth": c.get("matches_ground_truth"),
            "error": c["error"],
        }
        for c in calls
    ]


def session_errors(label: str, session: dict[str, Any], evaluation: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not session["tool"]["listed"]:
        errors.append(f"{label} session: {TOOL_NAME} is not listed by the server")
    elif session["tool"]["read_only_hint"] is not True:
        errors.append(f"{label} session: {TOOL_NAME} is not annotated read-only")
    for phase in ("warmup_calls", "measured_calls"):
        failed: dict[str, int] = {}
        for call in session[phase]:
            if call["status"] != "ok":
                failed[call["status"]] = failed.get(call["status"], 0) + 1
        if failed:
            errors.append(f"{label} session: failed {phase.replace('_', ' ')} {failed}")
    mismatched = evaluation["responses_checked"] - evaluation["responses_matching_ground_truth"]
    if mismatched:
        errors.append(f"{label} session: {mismatched} response(s) did not match the SQLite ground truth")
    if session["server_stderr"]["error_lines"]:
        errors.append(f"{label} session: server logged {session['server_stderr']['error_lines']} error line(s)")
    return errors


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


def _fmt(value: Any, unit: str = "") -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:,.3f}{unit}"
    return f"{value}{unit}"


def _latency_table(rows: Sequence[tuple[str, dict[str, Any]]]) -> list[str]:
    out = [
        "| Measurement | n | median | p95 | min | max | mean | stdev |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for label, s in rows:
        out.append(
            f"| {label} | {s['n']} | {_fmt(s['median_ms'])} | {_fmt(s['p95_ms'])} | {_fmt(s['min_ms'])} | "
            f"{_fmt(s['max_ms'])} | {_fmt(s['mean_ms'])} | {_fmt(s['stdev_ms'])} |"
        )
    return out


def render_markdown(report: dict[str, Any]) -> str:
    env = report["environment"]
    hw, sw, proj = env["hardware"], env["software"], env["project"]
    ds, cfg, fx = report["dataset"], report["configuration"], report["fixture"]
    primary, instrumented = report["mcp_tool_latency"], report["instrumented_session"]
    corr = report["correctness"]
    detail = corr["detailed_comparison"] or {}
    counts = detail.get("record_counts") or {}
    lat = primary["evaluation"]["latency_successful_calls"]
    verdict = "PASS" if report["overall_pass"] else "FAIL"
    commit = (proj["git_commit"] or "unknown")[:12]

    lines: list[str] = [
        "# read_health_data retrieval benchmark",
        "",
        f"Generated {report['generated_at_utc']} by `scripts/benchmark_retrieval.py` at commit `{commit}` "
        f"(package {proj['package_version']}). Every number below was measured in that run.",
        "",
        f"**Overall: {verdict}.** MCP tool latency over stdio for a {cfg['window_days']}-day range: "
        f"**median {_fmt(lat['median_ms'], ' ms')}, p95 {_fmt(lat['p95_ms'], ' ms')}** "
        f"({lat['n']} successful of {cfg['iterations']} measured calls). "
        f"{corr['responses_matching_ground_truth']} of {corr['responses_checked']} responses matched the "
        "independent SQLite ground truth exactly.",
        "",
        "## 1. Methodology",
        "",
        f"- **Fixture.** A fresh SQLite file in a new temporary directory, seeded with "
        f"`init_db.py --demo --db-path <tmp>` (seed {fx['seed']}, the {fx['days']} days ending the day before "
        "the run). The server and init_db.py get an explicit environment whose `HEALTH_DB_PATH` is that file; "
        "default personal-database paths are only `stat()`-ed, before and after, to show they did not change. "
        "The directory is deleted afterwards.",
        f"- **Range.** {cfg['window_days']} days, {cfg['start_date']} to {cfg['end_date']}, centred in the "
        "dataset so there is data outside both ends (a leak past either boundary would show).",
        f"- **Transport.** `fastmcp.Client` starts `server.py` as a subprocess on the same interpreter and speaks "
        f"MCP over stdio, as local desktop clients do. Per session: initialize, `tools/list`, {cfg['warmup']} "
        f"warm-up calls, then {cfg['iterations']} measured calls, one at a time, same arguments each time.",
        "- **Timed interval.** `time.perf_counter_ns()` (monotonic) around `Client.call_tool_mcp()` only: "
        "request serialization, the stdio pipes, server dispatch and argument validation, middleware, the tool "
        "body (database bootstrap check, read-only connection, query, result model), result serialization, and "
        "parsing into `CallToolResult`. Responses are checked after the clock stops.",
        f"- **Failures.** Each call is recorded as ok, tool_error, timeout or exception (per-call timeout "
        f"{cfg['call_timeout_s']} s). None is dropped: section 4 gives statistics over successful calls and over "
        "every measured attempt, and the JSON lists every call.",
        f"- **Percentiles.** {PERCENTILE_METHOD}.",
        "- **Not measured.** No language model is involved, so no figure here includes LLM inference, prompting, "
        "tool routing, or an assistant's end-to-end response time. Server startup is reported on its own and "
        "excluded from tool latency.",
        "",
        "Three latencies are kept apart:",
        "",
        "1. **MCP tool latency** (headline): the client-observed stdio round trip, server in its default "
        "configuration.",
        "2. **Server-side handler time**: from a second, separate session with the project's "
        "`QS_TOOL_TELEMETRY_PATH` sink on. `ToolTelemetryMiddleware` times each call inside the server, without "
        "transport or JSON-RPC framing. The sink appends a line per call, so that session's round trips are "
        "shown separately and not mixed into (1).",
        "3. **SQLite execution time**: the independent ground-truth query, timed in the benchmark process on "
        "the same file. A lower bound for the database share of a call, not the server's own code path.",
        "",
        "## 2. Environment",
        "",
        "| | |",
        "|---|---|",
        f"| CPU | {hw['cpu_model']} ({hw['logical_cores']} logical cores, {hw['machine']}) |",
        f"| RAM | {_fmt(hw['ram_gib'])} GiB ({hw['ram_bytes']} bytes) |",
        f"| CPU frequency governor (cpu0) | {hw['cpu0_scaling_governor'] or 'n/a'} |",
        f"| Load average at start (1/5/15 min) | {hw['load_average_at_start']} |",
        f"| OS / kernel | {sw['os_pretty_name'] or sw['os']} / {sw['os']} {sw['kernel']} |",
        f"| Python | {sw['python_implementation']} {sw['python_version']} |",
        f"| SQLite | {sw['sqlite_version']} |",
        f"| FastMCP / mcp / pydantic | {sw['fastmcp_version']} / {sw['mcp_version']} / {sw['pydantic_version']} |",
        f"| Package version (pyproject.toml) | {proj['package_version']} |",
        f"| MCP serverInfo (name / version) | {primary['server_info']['name']} / {primary['server_info']['version']} "
        + (
            "(equals the FastMCP version: server.py passes no version of its own) |"
            if primary["server_info"]["version"] == sw["fastmcp_version"]
            else "|"
        ),
        f"| Git commit | `{proj['git_commit']}` ({proj['git_branch']}; uncommitted tracked changes: "
        f"{proj['git_tracked_changes']}) |",
        f"| MCP protocol version | {primary['server_info']['protocol_version']} |",
        f"| Clock | {env['clock']['function']} ({env['clock']['implementation']}, monotonic: "
        f"{env['clock']['monotonic']}, resolution {env['clock']['resolution_s']} s) |",
        "",
        "## 3. Dataset",
        "",
        "| | |",
        "|---|---|",
        f"| Date range | {ds['date_range']['first']} to {ds['date_range']['last']} "
        f"({ds['date_range']['distinct_dates']} dates with data, {ds['date_range']['calendar_days']} calendar days) |",
        f"| measurements rows | {ds['measurements_rows']} |",
        f"| daily_metrics rows | {ds['daily_metrics_rows']} |",
        "| daily_metrics rows per metric | "
        + ", ".join(f"{m}: {n}" for m, n in ds["daily_metrics_rows_per_metric"].items())
        + " |",
        f"| Database file size | {ds['file_sizes_before']['db_bytes']} bytes after seeding; "
        f"{ds['file_sizes_after']['db_bytes']} bytes (+ {ds['file_sizes_after']['wal_bytes']} bytes WAL) "
        "after the run |",
        f"| Benchmark range | {cfg['start_date']} to {cfg['end_date']}: {counts.get('expected')} dates with data |",
        f"| Seeded values match the demo generator | {fx['matches_generator']} ({fx['stored_values']} of "
        f"{fx['expected_values']} values) |",
        f"| Dataset fingerprint (SHA-256 by day index) | `{fx['dataset_sha256_by_day_index']}` |",
        "",
        "The fingerprint hashes (day index, metric, value) rather than calendar dates, so it stays the same on "
        "every run while the demo generator and its seed are unchanged.",
        "",
        "## 4. Latency",
        "",
        "All values in milliseconds.",
        "",
        *_latency_table(
            [
                ("**MCP tool latency**, successful measured calls", lat),
                ("MCP tool latency, every measured attempt", primary["evaluation"]["latency_all_measured_attempts"]),
                ("MCP tool latency, warm-up calls (excluded above)", primary["evaluation"]["latency_warmup_calls"]),
                ("Server-side handler time (instrumented session)", instrumented["server_side_latency"]),
                ("Round trip in the instrumented session", instrumented["evaluation"]["latency_successful_calls"]),
                ("SQLite ground-truth query, open connection", report["sqlite_query_latency"]["query_only"]),
                ("SQLite connect + query + close", report["sqlite_query_latency"]["connect_query_close"]),
            ]
        ),
        "",
        f"Measured-call outcomes, headline session: {primary['evaluation']['measured_status_counts']}; "
        f"instrumented session: {instrumented['evaluation']['measured_status_counts']}. "
        "Every call's latency is in the JSON report.",
        "",
        "| Server startup (excluded from tool latency) | headline session | instrumented session |",
        "|---|---:|---:|",
        f"| Spawn to MCP initialized (process start, imports, initialize handshake) | "
        f"{_fmt(primary['startup']['spawn_to_initialized_ms'], ' ms')} | "
        f"{_fmt(instrumented['startup']['spawn_to_initialized_ms'], ' ms')} |",
        f"| First tools/list | {_fmt(primary['startup']['first_list_tools_ms'], ' ms')} | "
        f"{_fmt(instrumented['startup']['first_list_tools_ms'], ' ms')} |",
        f"| Shutdown | {_fmt(primary['startup']['shutdown_ms'], ' ms')} | "
        f"{_fmt(instrumented['startup']['shutdown_ms'], ' ms')} |",
        "",
        "## 5. SQLite ground-truth comparison",
        "",
        f"Reference: `{_GROUND_TRUTH_SQL}` on a `mode=ro` connection, pivoted to one row per date. It does not "
        "use the tool's own query helper. Only serialization is normalized (an int and a float of equal value "
        "are equal); there is no tolerance, rounding or null coalescing.",
        "",
        f"- Responses checked (warm-up and measured, both sessions): {corr['responses_checked']}; "
        f"matched exactly: {corr['responses_matching_ground_truth']}.",
        "- Detail for the first measured call of the headline session: "
        f"**{'PASS' if detail.get('passed') else 'FAIL'}**",
        "",
        "| Check | Result |",
        "|---|---|",
        f"| Records expected / returned | {counts.get('expected')} / {counts.get('returned')} |",
        f"| Exact row matches | {detail.get('exact_matches')} |",
        f"| Missing records | {len(detail.get('missing_records', []))} |",
        f"| Unexpected records | {len(detail.get('unexpected_records', []))} |",
        f"| Dates outside the requested range | {len(detail.get('out_of_range_dates', []))} |",
        f"| Duplicate dates | {len(detail.get('duplicate_dates', []))} |",
        f"| Value mismatches | {len(detail.get('value_mismatches', []))} |",
    ]
    for name, ok in (detail.get("envelope_checks") or {}).items():
        lines.append(f"| {name.replace('_', ' ').capitalize()} | {'yes' if ok else 'NO'} |")
    lines += [
        "",
        "| Metric | dates compared | matched | DB has a value | DB null and response null |",
        "|---|---:|---:|---:|---:|",
    ]
    for metric, s in (detail.get("per_metric") or {}).items():
        label = f"**{metric}**" if metric in ("sleep_hours", "resting_heart_rate") else metric
        lines.append(
            f"| {label} | {s['compared']} | {s['matched']} | {s['expected_values']} | "
            f"{s['nulls_matched']} of {s['expected_nulls']} |"
        )
    for title, key in (("Missing records", "missing_records"), ("Unexpected records", "unexpected_records")):
        if detail.get(key):
            lines += ["", f"{title}: {', '.join(detail[key])}"]
    if detail.get("value_mismatches"):
        lines += ["", "Value mismatches (first 20):", ""]
        lines += [
            f"- {m['date']} {m['metric']}: expected {m['expected']!r}, got {m['actual']!r} ({m['kind']})"
            for m in detail["value_mismatches"][:20]
        ]
    lines += ["", "## 6. Errors and limitations", ""]
    if report["errors"]:
        lines.append("Errors in this run:")
        lines.append("")
        lines += [f"- {e}" for e in report["errors"]]
    else:
        lines.append("Errors in this run: none. No call failed or timed out, and no check failed.")
    lines += [
        "",
        f"Isolation: personal database paths unchanged: {report['isolation']['personal_db_untouched']}; "
        f"temporary directory removed: {report['isolation']['temp_dir_removed']}.",
        "",
        "Limitations:",
        "",
    ]
    lines += [f"- {item}" for item in report["limitations"]]
    lines.append("")
    return "\n".join(lines)


LIMITATIONS = [
    "One machine, one run, one client making sequential calls: no concurrency and no run-to-run variance "
    "estimate. Background load is not controlled; the load average at start is recorded.",
    "The dataset is the small 60-day demo. Latency on a multi-year personal database will differ, and this "
    "report does not extrapolate to one.",
    "The OS page cache is warm (the database was just written, and warm-up calls come first). Cold-cache disk "
    "reads are not measured.",
    "Each read_health_data call runs the server's database bootstrap (a writable connection and ensure_schema) "
    "before its read-only query. That is real per-call cost and is part of the measured tool latency.",
    "Server-side handler time comes from a separate, instrumented session, so it cannot be subtracted "
    "call-by-call from the headline round trips.",
    "The SQLite figures time the benchmark's own reference query in the benchmark process, not the server's "
    "query helper in the server process.",
    "fastmcp's client-side hydration of result.data is excluded (call_tool_mcp is used); a client that builds "
    "it spends extra time on top of these figures.",
    "No LLM is involved: none of these numbers is an assistant's end-to-end response time.",
    "server.py and init_db.py work out their default data directory at import time even when HEALTH_DB_PATH is "
    "set, which probes (and may create) the checkout's data/ directory. No database there is opened; the "
    "stat() check above covers the database files.",
    "Calendar dates depend on the run day (init_db.py --demo seeds the 60 days ending yesterday); the values "
    "are deterministic, as the fingerprint shows.",
]


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def seed_demo_database(db_path: Path) -> dict[str, Any]:
    t0 = time.perf_counter_ns()
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "init_db.py"), "--demo", "--db-path", str(db_path)],
        cwd=REPO_ROOT,
        env=build_server_env(db_path, None),
        capture_output=True,
        text=True,
        timeout=300,
    )
    elapsed = (time.perf_counter_ns() - t0) / 1e6
    if proc.returncode != 0:
        raise RuntimeError(f"init_db.py --demo exited with {proc.returncode}: {proc.stderr[-2000:]}")
    return {"command": "init_db.py --demo --db-path <tmp>/health.db", "exit_code": 0, "duration_ms": round(elapsed, 3)}


async def run_benchmark(
    warmup: int, iterations: int, call_timeout_s: float, startup_timeout_s: float
) -> dict[str, Any]:
    if warmup < 0 or iterations < 1:
        raise ValueError("warmup must be >= 0 and iterations >= 1")
    errors: list[str] = []
    personal_paths = _personal_db_candidates()
    stat_before = _stat_snapshot(personal_paths)
    environment = collect_environment()

    tmp_dir = Path(tempfile.mkdtemp(prefix="qs-retrieval-bench-"))
    try:
        db_path = (tmp_dir / "health.db").resolve()
        if db_path in personal_paths:  # cannot happen with mkdtemp; checked anyway
            raise RuntimeError("benchmark database path collides with a personal database path")
        seeding = seed_demo_database(db_path)
        sizes_before = _file_sizes(db_path)
        dataset = collect_dataset_facts(db_path)
        first_day = date.fromisoformat(dataset["date_range"]["first"])
        last_day = date.fromisoformat(dataset["date_range"]["last"])
        fixture = check_fixture(db_path, first_day)
        if not fixture["matches_generator"]:
            errors.append("the seeded database does not match the demo generator's output")

        start_day, end_day = choose_window(first_day, last_day)
        start, end = start_day.isoformat(), end_day.isoformat()
        truth = ground_truth(db_path, start, end)

        primary = await run_session(
            db_path, start, end, warmup, iterations, call_timeout_s, startup_timeout_s, tmp_dir / "server-1.stderr"
        )
        primary_eval = evaluate_session(primary, truth, start, end)

        instrumented = await run_session(
            db_path,
            start,
            end,
            warmup,
            iterations,
            call_timeout_s,
            startup_timeout_s,
            tmp_dir / "server-2.stderr",
            telemetry_path=tmp_dir / "telemetry.jsonl",
        )
        instrumented_eval = evaluate_session(instrumented, truth, start, end)
        telemetry = instrumented.pop("telemetry_records")
        if len(telemetry) != warmup + iterations:
            errors.append(f"telemetry recorded {len(telemetry)} {TOOL_NAME} calls, expected {warmup + iterations}")
        measured_telemetry = telemetry[warmup:]
        server_side = summarize_latencies([float(r["duration_ms"]) for r in measured_telemetry if r.get("success")])

        sqlite_timing = time_sqlite_query(db_path, start, end, warmup, iterations)
        sizes_after = _file_sizes(db_path)
        # The server only reads this range; re-querying shows the reference did not move during the run.
        if ground_truth(db_path, start, end) != truth:
            errors.append("the ground truth changed during the run")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    personal_untouched = _stat_snapshot(personal_paths) == stat_before
    if not personal_untouched:
        errors.append("a default personal database file changed during the run")
    errors += session_errors("headline", primary, primary_eval)
    errors += session_errors("instrumented", instrumented, instrumented_eval)

    checked = primary_eval["responses_checked"] + instrumented_eval["responses_checked"]
    matching = primary_eval["responses_matching_ground_truth"] + instrumented_eval["responses_matching_ground_truth"]
    detailed = primary_eval.pop("detailed_comparison")
    instrumented_eval.pop("detailed_comparison")
    correctness_pass = bool(detailed and detailed["passed"]) and checked == matching and checked > 0
    dataset.update({"file_sizes_before": sizes_before, "file_sizes_after": sizes_after})

    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "overall_pass": not errors and correctness_pass,
        "configuration": {
            "tool": TOOL_NAME,
            "transport": "stdio: fastmcp.Client + StdioTransport, server.py as a subprocess",
            "client_call": "Client.call_tool_mcp",
            "warmup": warmup,
            "iterations": iterations,
            "call_timeout_s": call_timeout_s,
            "startup_timeout_s": startup_timeout_s,
            "window_days": WINDOW_DAYS,
            "start_date": start,
            "end_date": end,
            "percentile_method": PERCENTILE_METHOD,
            "units": "milliseconds",
        },
        "environment": environment,
        "seeding": seeding,
        "dataset": dataset,
        "fixture": fixture,
        "isolation": {
            "method": "stat() of default personal database paths (and -wal/-shm/-journal) before and after; "
            "never opened",
            "personal_db_paths_checked": len(personal_paths),
            "personal_db_untouched": personal_untouched,
            "temp_dir_removed": not tmp_dir.exists(),
            "subprocess_env_keys": sorted(build_server_env(Path("health.db"), None)),
        },
        "mcp_tool_latency": {
            "description": "Client-observed stdio round trip of tools/call read_health_data, default server "
            "configuration. Headline figure.",
            "server_info": primary["server_info"],
            "tool": primary["tool"],
            "startup": primary["startup"],
            "server_stderr": primary["server_stderr"],
            "evaluation": primary_eval,
            "warmup_calls": _serializable_calls(primary["warmup_calls"]),
            "measured_calls": _serializable_calls(primary["measured_calls"]),
        },
        "instrumented_session": {
            "description": "Separate session with QS_TOOL_TELEMETRY_PATH set. server_side_latency is "
            "ToolTelemetryMiddleware's in-server duration (no transport). Round trips here include the sink write.",
            "server_side_latency": server_side,
            "server_side_measured_ms": [round(float(r["duration_ms"]), 3) for r in measured_telemetry],
            "startup": instrumented["startup"],
            "server_stderr": instrumented["server_stderr"],
            "evaluation": instrumented_eval,
            "measured_calls": _serializable_calls(instrumented["measured_calls"]),
        },
        "sqlite_query_latency": {
            "description": "The independent ground-truth query, timed in the benchmark process (not the server's "
            "code path).",
            **sqlite_timing,
        },
        "llm_end_to_end_latency": {"measured": False, "reason": "No language model is involved in this benchmark."},
        "correctness": {
            "reference": "read-only SQLite query over daily_metrics for the same range",
            "normalization": "an int and a float of equal numeric value are equal; nothing else is normalized",
            "responses_checked": checked,
            "responses_matching_ground_truth": matching,
            "detailed_comparison": detailed,
            "passed": correctness_pass,
        },
        "errors": errors,
        "limitations": LIMITATIONS,
    }


def write_reports(report: dict[str, Any], output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / JSON_REPORT_NAME
    md_path = output_dir / MARKDOWN_REPORT_NAME
    json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, md_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Benchmark read_health_data over a real MCP stdio session against an isolated demo database."
    )
    parser.add_argument("--warmup", type=int, default=DEFAULT_WARMUP, help="Warm-up calls (default: %(default)s).")
    parser.add_argument(
        "--iterations", type=int, default=DEFAULT_ITERATIONS, help="Measured calls (default: %(default)s)."
    )
    parser.add_argument(
        "--call-timeout", type=float, default=DEFAULT_CALL_TIMEOUT_S, help="Per-call timeout in seconds."
    )
    parser.add_argument(
        "--startup-timeout",
        type=float,
        default=DEFAULT_STARTUP_TIMEOUT_S,
        help="Server initialize timeout in seconds.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Where to write retrieval_benchmark.json and retrieval_benchmark.md (default: %(default)s).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = asyncio.run(run_benchmark(args.warmup, args.iterations, args.call_timeout, args.startup_timeout))
    json_path, md_path = write_reports(report, args.output_dir)
    lat = report["mcp_tool_latency"]["evaluation"]["latency_successful_calls"]
    corr = report["correctness"]
    print(
        f"{'PASS' if report['overall_pass'] else 'FAIL'}: {TOOL_NAME} median {lat['median_ms']} ms, "
        f"p95 {lat['p95_ms']} ms over {lat['n']} successful calls; "
        f"{corr['responses_matching_ground_truth']}/{corr['responses_checked']} responses matched SQLite."
    )
    for error in report["errors"]:
        print(f"  error: {error}", file=sys.stderr)
    print(f"Wrote {json_path} and {md_path}")
    return 0 if report["overall_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
