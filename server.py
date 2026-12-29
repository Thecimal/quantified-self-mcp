"""
Quantified Self MCP Server
===========================

A local Model Context Protocol (MCP) server that lets an LLM query your own
health data — without any of it leaving your machine.

Tools exposed:
- read_health_data: daily steps, sleep hours, resting heart rate, weight,
  workout minutes, mood, and water intake
- log_daily_metric: record one or more of those metrics for a given day
- clear_metric: blank out a single metric for a given day, undoing a bad
  log_daily_metric call
- log_measurement: record a single raw, timestamped observation (with
  source/unit) instead of a whole day's summary
- read_measurements: read back raw measurement rows, filterable by
  metric/date range/source
- aggregate_measurements: preview what a source-priority resolution of a
  day's raw measurements would look like, alongside daily_metrics' actual
  (all-sources) current value for that day
- get_metric_provenance: break a metric's readings for a day down by
  source, to spot when two sources disagree

Resources exposed (read-only, addressed by URI rather than invoked):
- health://metrics/schema: valid range and privacy status for each metric
- health://day/{date}: one day's metrics, equivalent to read_health_data
  with start_date == end_date == date

Reads from a local SQLite file under ./data/ (created by init_db.py — see
README.md). This file makes no network calls, so nothing you log or read
ever leaves your machine. read_health_data's connection is opened
read-only whenever possible, so that tool specifically cannot modify your
data; log_daily_metric and clear_metric are the deliberate exceptions.
Neither writes daily_metrics directly — it's a database-maintained
projection over the measurements table (see db/schema.sql,
db/invariant.py), kept in sync by SQLite triggers the moment a
measurement is written; log_daily_metric/clear_metric/log_measurement
only ever insert/delete plain measurements rows — there is no way for
any of these tools to run arbitrary SQL.

Test it on its own with the MCP Inspector:
    fastmcp dev inspector server.py
(or `npx @modelcontextprotocol/inspector python server.py`, which works
regardless of which MCP framework a server is built with.)

In normal use, this file is launched as a subprocess by an MCP client
such as Claude Desktop, which talks to it over stdio — see README.md.
"""

import argparse
import ipaddress
import logging
import os
import re
import sqlite3
import sys
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from datetime import date as date_type
from datetime import timedelta
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlsplit

from fastmcp import FastMCP
from fastmcp import settings as fastmcp_settings
from fastmcp.exceptions import ResourceError, ToolError
from fastmcp.server.http import StarletteWithLifespan
from mcp.types import ToolAnnotations
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

__version__ = "0.13.0"

from analytics import (
    Point,
    calculate_trend,
    compare_periods,
    detect_anomalies,
    find_correlations,
)
from analytics import baseline as compute_baseline
from data_health import DEFAULT_STALE_AFTER_DAYS, compose_data_health, merge_data_health
from errors import (
    ERR_DATABASE_ERROR,
    ERR_DATABASE_LOCKED,
    ERR_INCOMPATIBLE_STATISTICS,
    ERR_INVALID_DATE,
    ERR_INVALID_FIELD,
    ERR_INVALID_RANGE,
    _is_locked_error,
    _tool_error,
)
from evidence import build_evidence
from http_auth import HTTP_BEARER_TOKEN_ENV, BearerAuthMiddleware, bearer_token_from_env
from logic import (
    MAX_RANGE_DAYS,
    METRIC_BOUNDS,
    STATISTIC_METRICS,
    compute_data_status,
    connect_writable,
    count_source_conflicts,
    daily_hrv_algorithms,
    daily_metrics_wide,
    db_error_types,
    default_data_dir,
    device_day_attribution,
    ensure_schema,
    parse_date,
    projected_source_summary,
    query_workout_sessions,
    resolve_range,
    statistic_compatibility,
)
from logic import (
    readonly_connection as _logic_readonly_connection,
)
from metric_registry import METRIC_KEYS
from privacy import (
    INT_METRIC_COLUMNS,  # noqa: F401 -- unused here, but tests/test_metric_registry.py reaches it via server.INT_METRIC_COLUMNS
    PRIVATE_FIELDS,
    _redact_private_fields,
)
from qs_evidence import (
    Assessment,
    ClaimDecision,
    SourceSummary,
    assess_anomaly,
    assess_baseline,
    assess_correlation,
    assess_trend,
    assess_window_comparison,
    cap_filtered,
    combine_decisions,
)
from schemas import (
    AnomalyPoint,
    BaselineStats,
    CalculateTrendResult,
    ChangeNote,
    ClaimDecisionOut,
    ClaimEvidence,
    ClaimEvidenceComparative,
    ComparePeriodsResult,
    CorrelationResult,
    DailyMetricsRow,
    DataHealth,
    DateRange,
    DetectAnomaliesResult,
    DeviceFilter,
    Evidence,
    ExplainMetricChangeResult,
    GetBaselineResult,
    GetMetricHistoryResult,
    GetRecentChangesResult,
    HealthDataSummary,  # noqa: F401 -- unused here, but tests/test_metric_registry.py reaches it via server.HealthDataSummary
    MetricDefinition,
    MetricSeriesPoint,
    StatisticCompatibility,
    TrendStats,
    WorkoutSessionRow,
)
from source_coverage import EPISODIC_METRICS, EPISODIC_STALE_AFTER_DAYS
from telemetry import ToolTelemetry, ToolTelemetryMiddleware
from tools.health import register_health_tools
from tools.measurements import register_measurement_tools
from tools.status import register_status_tools
from tools.workouts import register_workout_tools

# The SQLite file never leaves this machine, but the *rows read out of it*
# do: whatever text a tool returns becomes part of the conversation sent to
# whichever LLM the MCP client is configured with. If that's a cloud-hosted
# model (as opposed to one running locally), your health data leaves your
# machine at that point, same as pasting it into a chat. This is true of any
# MCP server, not something specific to a bug here — so each tool's own
# docstring below places this exact paragraph right after its opening
# summary, before "Args:" (verbatim, so it shows up in the tool description
# an LLM/agent actually sees — see tests/test_server.py's comment on why
# position matters here, not just wording). Kept here too as the single
# source of truth for that wording, and to let tests/test_server.py assert
# every registered tool's *protocol-level* description still carries it
# word-for-word rather than the warning silently drifting, moving to a
# position that gets dropped, or being removed by a future edit.
#
# Written without the docstrings' own 4-space indentation on continuation
# lines: FastMCP derives each tool's description via inspect.getdoc(), which
# dedents a docstring before parsing it, so that indentation never survives
# into what a client actually receives — matching against the undedented
# form here would silently never match.
CLOUD_MODEL_WARNING = (
    "Privacy note: this server and its SQLite file are entirely local, but\n"
    "the data returned by this tool becomes part of the conversation sent\n"
    "to whatever model the calling client is configured with. If that\n"
    "model runs in the cloud rather than on your machine, treat this the\n"
    "same as pasting the data into a chat with that provider."
)

# All non-date columns in daily_metrics, in the order they're selected and
# reported. Derived from metric_registry.METRICS; the DailyMetricsRow and
# HealthDataSummary models and log_daily_metric's parameters below still
# list each metric by hand (tests/test_metric_registry.py fails if the
# models drift from the registry).
METRIC_COLUMNS = list(METRIC_KEYS)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Can be overridden with an environment variable — handy if you'd rather
# point this at data living somewhere else on disk. Set this in the "env"
# block of your Claude Desktop config if you need to (see README.md).
#
# The default itself adapts to how this project was installed: a source
# checkout gets data/ next to this file (matching README.md's "Project
# structure" and what CI expects); a system-wide `pip install` — where
# this file lives inside site-packages, not writable by an ordinary user
# — falls back to a per-user data directory instead. See
# logic.default_data_dir for the exact rule.
BASE_DIR = Path(__file__).resolve().parent
HEALTH_DB_PATH = Path(os.environ.get("HEALTH_DB_PATH", default_data_dir(BASE_DIR) / "health.db")).expanduser()

# This server talks to its client over stdio. Anything written to stdout
# (e.g. a stray print()) would corrupt that channel and break the
# connection, so all logging is routed to stderr instead, which is safe.
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("quantified-self-mcp")

# mask_error_details=True: an unexpected internal error (corrupt DB, disk
# issue, etc.) is reduced to a generic message instead of leaking a raw
# Python traceback — including local file paths — to whatever LLM is
# calling this tool. Errors the model can actually act on (bad date format,
# a too-wide range, a locked database) are raised as ToolError below, and
# ToolError messages are always delivered to the client in full regardless
# of this setting.
TOOL_ROUTING_INSTRUCTIONS = (
    "TOOL ROUTING:\n"
    "\n"
    "For recording data:\n"
    "- simple daily metric (one value/day, e.g. steps, weight, mood) -> log_daily_metric\n"
    "- individual timestamped observation (has its own time/source, or a day may have several) -> log_measurement\n"
    "- workout/exercise session -> log_workout_session\n"
    "\n"
    "For retrieving data:\n"
    "- broad/general health data across multiple metrics -> read_health_data\n"
    "- individual raw measurement rows -> read_measurements\n"
    "- workout sessions -> read_workout_sessions\n"
    "- history/trend of one specific metric -> get_metric_history\n"
    "\n"
    "For analysis (why/trend/change/comparison/correlation):\n"
    "- why did one specific metric look like that on a given day -> explain_metric_change\n"
    "- broad scan of what changed lately across all metrics -> get_recent_changes\n"
    "- where a value came from, or whether sources agree -> get_metric_provenance\n"
    "\n"
    "For data currency (check before trusting any analysis):\n"
    "- how current/complete the database is (CURRENT, STALE, INCOMPLETE, NO_DATA, IMPORT_FAILED) -> get_data_status\n"
    "- which imports ran, and whether the last one failed -> get_import_status\n"
)


@asynccontextmanager
async def _lifespan(_server: FastMCP) -> AsyncIterator[None]:
    """Create or migrate the database before any request is accepted. A failure propagates, so the server does
    not start on a database it could not initialize."""
    try:
        _ensure_db(HEALTH_DB_PATH)
    except Exception:
        logger.exception("Could not initialize the database at %s; the server will not start.", HEALTH_DB_PATH)
        raise
    yield


class _SecuredFastMCP(FastMCP):
    """FastMCP whose every HTTP app carries the Host/Origin guard and then bearer authentication.

    http_app() is what mcp.run(), `fastmcp run` and `server:app` all build their app with, so none of them can
    serve a route without both checks. stdio does not use it.
    """

    def http_app(self, path=None, middleware=None, *args, **kwargs) -> StarletteWithLifespan:
        stack = list(middleware or [])
        if not any(m.cls is HttpHostOriginGuard for m in stack):
            stack.insert(0, Middleware(HttpHostOriginGuard))
            kwargs["host_origin_protection"] = False  # see the note above HttpHostOriginGuard
        stack.append(Middleware(BearerAuthMiddleware))  # innermost: runs after Host/Origin validation
        return super().http_app(path, stack, *args, **kwargs)


mcp = _SecuredFastMCP(
    "Quantified Self", instructions=TOOL_ROUTING_INSTRUCTIONS, mask_error_details=True, lifespan=_lifespan
)

# One central, privacy-safe record of every tool call (name, success, duration, error category; never arguments,
# results or messages). In memory only unless QS_TOOL_TELEMETRY_PATH is set. See telemetry.py.
tool_telemetry = ToolTelemetry.from_env()
mcp.add_middleware(ToolTelemetryMiddleware(tool_telemetry))

# ---------------------------------------------------------------------------
# HTTP transport: Host / Origin validation (DNS-rebinding protection)
# ---------------------------------------------------------------------------
# Applies only to the optional HTTP transport; stdio never goes through it.
#
# Why not the library guards: FastMCP's HostOriginGuardMiddleware is off by default, answers 421 rather than 403,
# and trusts a loopback Origin on any port (so a page served by any other local web server passes); the MCP SDK's
# TransportSecurityMiddleware is switched off by FastMCP and can't be configured through it. This guard is the
# smallest replacement: exact matches only (no wildcards, no suffix or substring matching) and 403 otherwise.
#
# This is not authentication (that is http_auth.BearerAuthMiddleware, which runs after this). It stops a browser
# page from reaching the server under an attacker's hostname or origin; a non-browser client can still send an
# allowed Host and no Origin, and is left to authentication.

HTTP_ALLOWED_HOSTS_ENV = "HEALTH_HTTP_ALLOWED_HOSTS"
HTTP_ALLOWED_ORIGINS_ENV = "HEALTH_HTTP_ALLOWED_ORIGINS"
_DEFAULT_HTTP_ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_HOST_HEADER_FORBIDDEN_CHARS = frozenset("@/\\?# \t\r\n")
_HOSTNAME_RE = re.compile(r"[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?)*")


def _canonical_hostname(name: str) -> str:
    """Lower-case a hostname; write an IP address in its canonical form (e.g. 0:0:0:0:0:0:0:1 -> ::1)."""
    name = name.lower()
    try:
        return str(ipaddress.ip_address(name))
    except ValueError:
        return name


def _host_header_hostname(value: str) -> str | None:
    """The hostname named by a Host header value, canonicalized, or None if the value is malformed.

    The port is checked for well-formedness but not compared: the hostname is what DNS rebinding controls.
    """
    if not value or any(ch in _HOST_HEADER_FORBIDDEN_CHARS for ch in value):
        return None
    try:
        parsed = urlsplit(f"//{value}")
        parsed.port  # noqa: B018 -- raises ValueError for a non-numeric or out-of-range port
    except ValueError:
        return None
    hostname = parsed.hostname
    if not hostname or (":" in hostname and not value.startswith("[")):
        return None
    return _canonical_hostname(hostname)


def _parse_origin(value: str) -> tuple[str, str, int] | None:
    """(scheme, hostname, port) of an http(s) origin, the port filled in from the scheme; None if malformed."""
    if not value or any(ch in " \t\r\n\\@" for ch in value):
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.path or parsed.query or parsed.fragment or "*" in value:
        return None
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return parsed.scheme, _canonical_hostname(parsed.hostname), port


def _parse_allowed_host(entry: str) -> str | None:
    """A configured trusted host: a hostname or IP address, with no port, scheme or wildcard."""
    candidate = entry[1:-1] if entry.startswith("[") and entry.endswith("]") else entry
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        pass
    candidate = candidate.lower()
    return candidate if _HOSTNAME_RE.fullmatch(candidate) else None


def _env_entries(name: str) -> list[str]:
    return [entry.strip() for entry in os.environ.get(name, "").split(",") if entry.strip()]


def _platform_hostname() -> str | None:
    """The public hostname a hosting platform assigned to this deployment, from the platform's own environment.

    Fly.io (which Manufact deploys to) sets FLY_APP_NAME on every machine and serves the app at
    <FLY_APP_NAME>.fly.dev. That exact name is trusted: a server on such a platform is publicly reachable at it
    anyway, so DNS rebinding (the attack the Host check exists for) gains nothing there. Any other name, a custom
    domain included, still needs HEALTH_HTTP_ALLOWED_HOSTS."""
    app_name = os.environ.get("FLY_APP_NAME", "").strip()
    return _parse_allowed_host(f"{app_name}.fly.dev") if app_name else None


def http_allowlists_from_env() -> tuple[frozenset[str], frozenset[tuple[str, str, int]]]:
    """The trusted Host names and Origins for the HTTP transport.

    Hosts: localhost, 127.0.0.1 and ::1, the platform-assigned hostname (see _platform_hostname), plus
    HEALTH_HTTP_ALLOWED_HOSTS. Origins: only HEALTH_HTTP_ALLOWED_ORIGINS (none by default). Raises ValueError naming
    every invalid entry, so a bad value stops the HTTP server from starting instead of being silently widened or
    dropped.
    """
    hosts = set(_DEFAULT_HTTP_ALLOWED_HOSTS)
    platform_host = _platform_hostname()
    if platform_host is not None:
        hosts.add(platform_host)
        logger.info("Trusting the Fly.io app hostname %s for HTTP requests (from FLY_APP_NAME).", platform_host)
    bad_hosts = []
    for entry in _env_entries(HTTP_ALLOWED_HOSTS_ENV):
        parsed = _parse_allowed_host(entry)
        if parsed is None:
            bad_hosts.append(entry)
        else:
            hosts.add(parsed)
    origins = set()
    bad_origins = []
    for entry in _env_entries(HTTP_ALLOWED_ORIGINS_ENV):
        parsed_origin = _parse_origin(entry)
        if parsed_origin is None:
            bad_origins.append(entry)
        else:
            origins.add(parsed_origin)
    problems = []
    if bad_hosts:
        problems.append(
            f"{HTTP_ALLOWED_HOSTS_ENV} has invalid entries {bad_hosts}: each must be a hostname or IP address "
            "with no scheme, port or wildcard (e.g. mcp.example.internal)"
        )
    if bad_origins:
        problems.append(
            f"{HTTP_ALLOWED_ORIGINS_ENV} has invalid entries {bad_origins}: each must be an exact origin, "
            "scheme://host[:port], with no path or wildcard (e.g. http://localhost:6274)"
        )
    if problems:
        raise ValueError("; ".join(problems))
    return frozenset(hosts), frozenset(origins)


# HttpHostOriginGuard replaces FastMCP's HostOriginGuardMiddleware, so every HTTP app here passes
# host_origin_protection=False. Since FastMCP 4.2.10, mcp.run(transport="http") switches FastMCP's guard on by
# default for a loopback bind, and that guard runs first: it does not know HEALTH_HTTP_ALLOWED_HOSTS / _ORIGINS, so
# it answered 421 for a host the operator had trusted, and its answers (421, any-port loopback origins accepted)
# differ from this guard's. Every FastMCP this project allows (>=4.0.3) accepts the argument.


class HttpHostOriginGuard:
    """ASGI middleware: answer 403 unless the Host is trusted and any Origin present is trusted.

    A request with no Origin header (what non-browser MCP clients send) is not rejected for that, but a missing
    Origin proves nothing about who is calling. `allowlists` defaults to http_allowlists_from_env(), read when
    the app's middleware stack is built (at server start-up), not at import.
    """

    def __init__(
        self,
        app: ASGIApp,
        allowlists: tuple[frozenset[str], frozenset[tuple[str, str, int]]] | None = None,
    ) -> None:
        self.app = app
        self.allowed_hosts, self.allowed_origins = allowlists if allowlists is not None else http_allowlists_from_env()

    def _untrusted_header(self, headers: Headers) -> str | None:
        hosts = headers.getlist("host")
        if len(hosts) != 1 or _host_header_hostname(hosts[0]) not in self.allowed_hosts:
            return "Host"
        origins = headers.getlist("origin")
        if origins and (len(origins) != 1 or _parse_origin(origins[0]) not in self.allowed_origins):
            return "Origin"
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        untrusted = self._untrusted_header(headers)
        if untrusted is None:
            await self.app(scope, receive, send)
            return
        scope["query_string"] = b""  # keep a credential wrongly put in the URL out of the access log
        # Only the offending header (repr-escaped, truncated) is logged; the request body is never read.
        logger.warning(
            "Rejected HTTP request with an untrusted %s header %r (403). See %s / %s.",
            untrusted,
            ", ".join(headers.getlist(untrusted.lower()))[:200],
            HTTP_ALLOWED_HOSTS_ENV,
            HTTP_ALLOWED_ORIGINS_ENV,
        )
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})  # before accept: the server answers 403
            return
        response = PlainTextResponse(f"Forbidden: untrusted {untrusted} header", status_code=403)
        await response(scope, receive, send)


# ASGI app for platforms that run this module directly under an ASGI server
# (e.g. `uvicorn server:app`), rather than invoking `python server.py`.
# Manufact's auto-detected Python build does exactly this, so this needs to
# exist at import time regardless of how main() below is invoked. It carries the same Host/Origin guard and
# bearer authentication as main()'s HTTP transport, configured from the environment when the ASGI server starts it.
# FastMCP's own Host/Origin guard is switched off explicitly (see the note above HttpHostOriginGuard).
app = mcp.http_app(middleware=[Middleware(HttpHostOriginGuard)], host_origin_protection=False)

# ---------------------------------------------------------------------------
# Database bootstrap
# ---------------------------------------------------------------------------


def _ensure_db(db_path: Path) -> None:
    """Run once at start-up (see _lifespan), never from a tool: create the
    database if it doesn't exist yet, and migrate it to the
    current schema either way (adds any columns introduced since the file
    was first created — see logic.ensure_schema).

    This allows the server to start cleanly in containerised or first-run
    environments (e.g. Glama) where init_db.py has not been run. The tool
    will return zero rows with a helpful note rather than crashing. It also
    means upgrading this project never requires deleting an existing
    database — old rows keep their values, new columns just read as null
    until you log data for them.
    """
    is_new = not db_path.exists()
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = connect_writable(db_path)
    try:
        ensure_schema(conn)
    finally:
        conn.close()
    if is_new:
        logger.info("Created empty database at %s — run init_db.py to populate it.", db_path)


@contextmanager
def _readonly_connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    """logic.readonly_connection, under the name this module's readers use. It never creates, migrates or
    repairs the database; start-up does that (see _lifespan)."""
    with _logic_readonly_connection(db_path) as conn:
        yield conn


class IncompatibleStatisticsError(ToolError):
    """[incompatible_statistics]: the values of a metric in the requested window are not all the same statistic
    (hrv_ms holding SDNN and RMSSD, or an unknown algorithm alongside another), so no combined result exists.
    Carries the compatibility report, so a caller scanning many metrics can leave this one out and say why."""

    def __init__(self, compatibility: StatisticCompatibility):
        self.compatibility = compatibility
        parts = []
        for g in compatibility.groups:
            where = g.source or "(unattributed)"
            if g.importer:
                where += f" via {g.importer}"
            if g.source_field:
                where += f", field {g.source_field}"
            parts.append(f"{g.hrv_algorithm} from {where} ({g.days} day(s), {g.first_date} to {g.last_date})")
        super().__init__(
            f"[{ERR_INCOMPATIBLE_STATISTICS}] {compatibility.metric} in this range mixes measurement algorithms "
            f"that are not the same statistic: {'; '.join(parts)}. SDNN and RMSSD are different statistics with "
            "no reliable conversion between them, and a value of unknown algorithm cannot be combined with either, "
            "or with unknown values of another source or field. Nothing was computed. Choose a range holding one "
            "algorithm, or see each source's values with get_metric_history or read_measurements."
        )


def _raise_db_error(exc: Exception) -> NoReturn:
    logger.error("Database error reading %s: %s", HEALTH_DB_PATH, exc)
    if _is_locked_error(exc):
        raise _tool_error(
            ERR_DATABASE_LOCKED,
            "Could not read the health database — it is locked by another process. Try again in a moment.",
        ) from exc
    raise _tool_error(
        ERR_DATABASE_ERROR,
        "Could not read the health database — it may be missing or corrupt. Try again, or re-run init_db.py.",
    ) from exc


def _fetch_metrics_series(
    metrics: list[str], start: date_type, end: date_type, incompatible: str = "raise"
) -> dict[str, list[Point]]:
    """Read each metric's (date, value) series from daily_metrics over one
    connection and one query, skipping the days where that metric is null.
    Returns {metric: series}. `incompatible` is what happens to a metric whose
    values in the window are not all one statistic (see _read_metrics_series).

    _fetch_metric_series is this for a single metric. A tool that needs many
    series (get_recent_changes reads every metric) should call this once, so
    it opens one connection and runs one query.

    Every Layer-2/Layer-3 tool below goes through this, so each gets the
    same two guardrails read_health_data already applies: an unrecognized
    metric name is rejected the same as an invalid_field error elsewhere in
    this file, and a metric listed in HEALTH_PRIVATE_FIELDS is refused
    outright rather than merely redacted — a baseline, trend, or anomaly
    flag computed from a private metric would leak its *shape* to the
    calling model even if the raw values were nulled out afterward, so
    "private" has to mean "never fed into analytics," not just "never
    printed raw." And a third: a series mixing measurement algorithms
    (hrv_ms as SDNN and RMSSD) never reaches a calculation.
    """
    return _read_metrics_series(metrics, start, end, [], incompatible=incompatible)[0]


def _read_metrics_series(
    metrics: list[str],
    start: date_type,
    end: date_type,
    source_windows: Sequence[tuple[str, date_type, date_type]],
    incompatible: str = "raise",
) -> tuple[dict[str, list[Point]], list[SourceSummary], dict[str, StatisticCompatibility]]:
    """_fetch_metrics_series (same guardrails, same errors), plus the source summary of each
    (metric, start, end) window in `source_windows`, read on the same connection so a caller that needs both
    (get_recent_changes) pays for one database setup, not two. Every window's metric must be one of `metrics`,
    so the privacy guardrail has already refused a private metric before any of its sources are read.

    Also returns the statistic compatibility (logic.statistic_compatibility) of every requested metric that has
    algorithm semantics (hrv_ms) over [start, end]. A metric whose observations there are not one statistic is
    handled per `incompatible`: "raise" (the default) raises IncompatibleStatisticsError before any value is
    returned, "drop" leaves it out of the series (a caller reports it from the compatibility dict), and "allow"
    returns it as stored, for a caller that only lists values and labels each one."""
    for metric in metrics:
        if metric not in METRIC_COLUMNS:
            raise _tool_error(ERR_INVALID_FIELD, f"metric must be one of: {', '.join(METRIC_COLUMNS)} — got {metric!r}")
        if metric in PRIVATE_FIELDS:
            raise _tool_error(
                ERR_INVALID_FIELD,
                f"{metric!r} is configured as private (HEALTH_PRIVATE_FIELDS) and can't be analyzed.",
            )
    assert all(m in metrics for m, _, _ in source_windows)
    assert incompatible in ("raise", "drop", "allow")
    compatibility: dict[str, StatisticCompatibility] = {}
    try:
        with _readonly_connection(HEALTH_DB_PATH) as conn:
            rows = daily_metrics_wide(conn, metrics, start.isoformat(), end.isoformat()) if metrics else []
            sources = [
                SourceSummary.from_mapping(projected_source_summary(conn, m, s_, e_)) for m, s_, e_ in source_windows
            ]
            for metric in metrics:
                found = statistic_compatibility(conn, metric, [(start, end)])
                if found is not None:
                    compatibility[metric] = StatisticCompatibility(**found)
    except db_error_types() as exc:
        _raise_db_error(exc)
    series = {
        metric: [Point(parse_date(row["date"], "date"), float(row[metric])) for row in rows if row[metric] is not None]
        for metric in metrics
    }
    for metric, found_compat in compatibility.items():
        if not found_compat.compatible:
            if incompatible == "raise":
                raise IncompatibleStatisticsError(found_compat)
            if incompatible == "drop":
                del series[metric]
    return series, sources, compatibility


def _fetch_metric_series(metric: str, start: date_type, end: date_type) -> list[Point]:
    """One metric's (date, value) series; see _fetch_metrics_series, which it calls
    with the same guardrails and the same errors."""
    return _fetch_metrics_series([metric], start, end)[metric]


def _fetch_covariates(start: date_type, end: date_type) -> dict[str, list[Point]]:
    """Every non-private metric's series, for testing whether a metric's missing days go with another metric's
    values (see qs_evidence.missingness). Private metrics are never read: a claim naming or reacting to one
    would leak its shape. A metric whose values in the window mix measurement algorithms is left out: its
    values are not one quantity, so testing against them would be testing against an artefact."""
    return _fetch_metrics_series([m for m in METRIC_COLUMNS if m not in PRIVATE_FIELDS], start, end, "drop")


def _hrv_algorithm_for(metric: str, windows: Sequence[tuple[date_type, date_type]]) -> str | None:
    """The compatibility boundary for one analysis. For a metric with algorithm semantics (hrv_ms), read every
    observation in the windows taken together -- so two periods compared against each other are checked as one
    -- and raise IncompatibleStatisticsError when they are not one statistic; otherwise return that one
    algorithm (None when there is no data). Every other metric, and a private one (refused by the series read
    that follows, without anything of it being read here), returns None without touching the database."""
    if metric not in STATISTIC_METRICS or metric in PRIVATE_FIELDS:
        return None
    try:
        with _readonly_connection(HEALTH_DB_PATH) as conn:
            found = statistic_compatibility(conn, metric, windows)
    except db_error_types() as exc:
        _raise_db_error(exc)
    if found is None:
        return None
    compatibility = StatisticCompatibility(**found)
    if not compatibility.compatible:
        raise IncompatibleStatisticsError(compatibility)
    return compatibility.hrv_algorithms[0] if compatibility.hrv_algorithms else None


def _baseline_stats(series: list[Point]) -> BaselineStats:
    return BaselineStats.model_validate(compute_baseline(series))


def _trend_stats(series: list[Point]) -> TrendStats:
    return TrendStats.model_validate(calculate_trend(series))


def _data_health(
    evidence: Evidence | Sequence[Evidence],
    decision: ClaimDecision | None = None,
    metric: str | Sequence[str] | None = None,
    source_summaries: list[dict] | None = None,
) -> DataHealth:
    """Data-quality state behind one analytical result (see data_health.py): each window's evidence combined
    with the dataset-level status, and the weakest window reported when a result rests on several. If the
    dataset status cannot be read, the result is still returned and says so in its reasons.

    `metric` (one name for every window, or one per window) turns on the source check: a window whose
    projected source changes inside it, whose winner was an unranked tie-break, or (for one metric over
    several windows) whose source differs from another window's, is reported as MIXED_SOURCES rather
    than presented as one anonymous series. So is a change between known device models, inside a window or
    between windows, even under one source name.

    `metric` also decides when a window counts as stale: an episodic metric (weight, workouts) is not
    expected daily, so it is judged against EPISODIC_STALE_AFTER_DAYS, the same policy source_coverage
    and get_data_status apply, instead of the daily-metric default."""
    evidences = [evidence] if isinstance(evidence, Evidence) else list(evidence)
    names: list[str] | None = None
    if metric is not None:
        names = [metric] * len(evidences) if isinstance(metric, str) else list(metric)
    dataset = None
    summaries: list[dict] = []
    try:
        with _readonly_connection(HEALTH_DB_PATH) as conn:
            dataset = compute_data_status(conn, date_type.today(), exclude_metrics=PRIVATE_FIELDS)
            if source_summaries is not None:
                summaries = source_summaries
            elif names is not None:
                summaries = [
                    projected_source_summary(
                        conn, name, date_type.fromisoformat(e.requested_start), date_type.fromisoformat(e.requested_end)
                    )
                    for e, name in zip(evidences, names, strict=True)
                ]
    except db_error_types() as exc:
        logger.error("Database error reading %s: %s", HEALTH_DB_PATH, exc)
    claim = decision.to_mcp() if decision is not None else {}
    issues: list[list[str]] = [[] for _ in evidences]
    for found, summary in zip(issues, summaries, strict=False):  # summaries is empty when the check is off
        if summary["unranked_conflict_days"]:
            found.append("unranked_source_conflict_in_window")
        if len(summary["sources"]) > 1:
            found.append("source_changed_within_window")
        if len(summary.get("device_models", ())) > 1:
            found.append("device_model_changed_within_window")
    if isinstance(metric, str) and len({tuple(s["sources"]) for s in summaries if s["sources"]}) > 1:
        for found in issues:
            found.append("source_changed_between_windows")
    known_models = {tuple(s["device_models"]) for s in summaries if s.get("device_models")}
    if isinstance(metric, str) and len(known_models) > 1:
        for found in issues:
            found.append("device_model_changed_between_windows")
    return DataHealth(
        **merge_data_health(
            [
                compose_data_health(
                    e.model_dump(),
                    dataset,
                    decision_tier=claim.get("tier"),
                    must_state=claim.get("must_state", ()),
                    source_issues=found,
                    stale_after_days=EPISODIC_STALE_AFTER_DAYS
                    if name in EPISODIC_METRICS
                    else DEFAULT_STALE_AFTER_DAYS,
                )
                for e, found, name in zip(
                    evidences, issues, names if names is not None else [""] * len(evidences), strict=True
                )
            ]
        )
    )


def _provenance_for(requests: Sequence[tuple[str, date_type, date_type]]) -> list[SourceSummary | None]:
    """Source summary (see logic.projected_source_summary) for each (metric, start, end) window, read on one
    connection, in request order. It feeds the PROVENANCE dimension so that source conflicts and source changes
    reach the ClaimDecision itself, not only data_health.

    A private metric reports no sources: nothing about it is read. An unreadable database yields None per window,
    which the evaluator treats as NOT_ASSESSED (it caps the claim), never as clean provenance."""
    try:
        with _readonly_connection(HEALTH_DB_PATH) as conn:
            return [
                SourceSummary((), 0)
                if metric in PRIVATE_FIELDS
                else SourceSummary.from_mapping(projected_source_summary(conn, metric, start, end))
                for metric, start, end in requests
            ]
    except db_error_types() as exc:
        logger.error("Database error reading source provenance from %s: %s", HEALTH_DB_PATH, exc)
        return [None] * len(requests)


def _claim_evidence(assessment: Assessment, evidence: Evidence) -> ClaimEvidence:
    """Canonical ClaimEvidence envelope for one assessed claim."""
    return ClaimEvidence(
        evidence=evidence,
        profile=assessment.profile,
        decision=ClaimDecisionOut(**assessment.decision.to_mcp()),
    )


def _claim_evidence_comparative(
    assessment: Assessment, evidence_a: Evidence, evidence_b: Evidence
) -> ClaimEvidenceComparative:
    """Canonical ClaimEvidenceComparative envelope for one assessed claim resting on two source coverages."""
    return ClaimEvidenceComparative(
        evidence_a=evidence_a,
        evidence_b=evidence_b,
        profile=assessment.profile,
        decision=ClaimDecisionOut(**assessment.decision.to_mcp()),
    )


def _migrated_claim_fields_comparative(assessment: Assessment, evidence_a: Evidence, evidence_b: Evidence) -> dict:
    """Result-model kwargs for a CorrelationResult (find_metric_correlation, and each correlated metric in
    explain_metric_change): the canonical ClaimEvidenceComparative `claim`, plus the still-deprecated
    evidence_a/evidence_b copies of claim.evidence_a/claim.evidence_b (never independently derived).
    `claim` is the only claim representation; there are no flat profile/decision fields."""
    claim = _claim_evidence_comparative(assessment, evidence_a, evidence_b)
    return {
        "claim": claim,
        "evidence_a": claim.evidence_a,
        "evidence_b": claim.evidence_b,
    }


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------
#
# Annotation conventions (all four hints are set explicitly on every tool;
# tests/test_mcp_client_integration.py pins the exact values over the wire):
#   - read_only_hint: True only if the tool never writes health data or files.
#   - destructive_hint: True if a call can overwrite or remove existing state
#     (a replaced value or file counts, not only a deleted row).
#   - idempotent_hint: True if repeating the same call leaves the same state.
#   - open_world_hint: always False; everything is local SQLite + local disk.
# Tools that only read the database use _readonly_connection, which cannot
# write. Creating and migrating it happens at start-up (_lifespan).


read_health_data, export_health_data_csv, log_daily_metric, clear_metric = register_health_tools(
    mcp,
    db_path=HEALTH_DB_PATH,
    logger=logger,
    readonly_connection=_readonly_connection,
    metric_columns=METRIC_COLUMNS,
)


# ---------------------------------------------------------------------------
# Raw measurements
# ---------------------------------------------------------------------------
#
# daily_metrics (above) is one row per day — good for "how many steps
# today" but not for "why did resting heart rate jump after that workout",
# which needs the individual observations: when each was taken, and where
# it came from. measurements is that finer-grained layer: every
# log_measurement call is its own row, never upserted over a previous one,
# so a day can hold several readings of the same metric. daily_metrics
# itself is a database-maintained projection over measurements (see
# db/schema.sql, db/invariant.py) — every log_measurement/log_daily_metric/
# import automatically keeps it in sync, using each metric's
# aggregation_rules method (sum/mean/last); nothing here needs to (or
# can) push a value into it by hand. aggregate_measurements previews what
# a source_priority resolution of a day's measurements would look like,
# without writing anything.


log_measurement, read_measurements, aggregate_measurements, get_metric_provenance = register_measurement_tools(
    mcp,
    db_path=HEALTH_DB_PATH,
    logger=logger,
    readonly_connection=_readonly_connection,
    metric_columns=METRIC_COLUMNS,
)


log_workout_session, read_workout_sessions = register_workout_tools(
    mcp,
    db_path=HEALTH_DB_PATH,
    logger=logger,
)


get_data_status, get_import_status = register_status_tools(
    mcp,
    db_path=HEALTH_DB_PATH,
    logger=logger,
    readonly_connection=_readonly_connection,
    private_fields=PRIVATE_FIELDS,
)


# ---------------------------------------------------------------------------
# Layer 2: Analytics
# ---------------------------------------------------------------------------
#
# Everything here is a thin MCP wrapper around a pure function in
# analytics.py: fetch one metric's series with _fetch_metric_series (which
# enforces HEALTH_PRIVATE_FIELDS), hand it to the analytics function, wrap
# the result in a Pydantic model. None of these tools call each other over
# MCP — they share plain Python functions instead, the same pattern
# log_daily_metric/clear_metric already use for logic.py.


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get metric history",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
def get_metric_history(
    metric: str, start_date: str | None = None, end_date: str | None = None
) -> GetMetricHistoryResult:
    """
    One metric's day-by-day values only, not the other metrics
    read_health_data always includes. Check "data_health" before trusting
    the points as complete.

    Do not use this tool when:
    - the request is broad/general, across multiple metrics at once -> use
      `read_health_data` instead.

    Privacy note: this server and its SQLite file are entirely local, but
    the data returned by this tool becomes part of the conversation sent
    to whatever model the calling client is configured with. If that
    model runs in the cloud rather than on your machine, treat this the
    same as pasting the data into a chat with that provider.

    Args:
        metric: One of steps, sleep_hours, resting_heart_rate, weight_kg,
            workout_minutes, mood, water_ml, heart_rate, hrv_ms. Rejected if
            configured as private via HEALTH_PRIVATE_FIELDS.
        start_date: First day to include, YYYY-MM-DD. Defaults to 30 days
            before end_date.
        end_date: Last day to include, YYYY-MM-DD. Defaults to today.
    """
    try:
        start, end = resolve_range(start_date, end_date, default_days=30)
    except ValueError as exc:
        raise _tool_error(ERR_INVALID_RANGE, str(exc)) from exc
    # A history only lists values, so a range mixing HRV algorithms is returned, not refused: each point is
    # labelled with its algorithm and hrv_compatibility says whether the points are one statistic.
    found, _sources, compatibility = _read_metrics_series([metric], start, end, [], incompatible="allow")
    series = found[metric]
    algorithms: dict[str, str] = {}
    if metric in STATISTIC_METRICS:
        try:
            with _readonly_connection(HEALTH_DB_PATH) as conn:
                algorithms = daily_hrv_algorithms(conn, start, end)
        except db_error_types() as exc:
            _raise_db_error(exc)
    evidence = Evidence(**build_evidence(series, start, end))
    return GetMetricHistoryResult(
        metric=metric,
        range=DateRange(start_date=start.isoformat(), end_date=end.isoformat()),
        points=[MetricSeriesPoint(date=p.day.isoformat(), value=p.value) for p in series],
        evidence=evidence,
        data_health=_data_health(evidence, metric=metric),
        hrv_compatibility=compatibility.get(metric),
        hrv_algorithm_by_date=(
            {p.day.isoformat(): algorithms[p.day.isoformat()] for p in series} if metric in STATISTIC_METRICS else None
        ),
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get metric baseline",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
def get_baseline(
    metric: str, start_date: str | None = None, end_date: str | None = None, device_model: str | None = None
) -> GetBaselineResult:
    """
    Compute "what's normal" for one metric over a window: mean, median, and
    standard deviation. The number every other analytics tool below measures
    against, so a wider window (60-90+ days) is more stable than
    read_health_data's 30-day default. Read `claim.decision`/`data_health`
    before stating it — a thin window caps how it may be reported. Null
    fields (n=0) mean no data in range, not an error.

    Do not use this tool when:
    - the user asks whether a metric is going up/down over time -> use
      `calculate_metric_trend` instead.
    - the user asks whether specific days looked unusual -> use
      `detect_metric_anomalies` instead.
    - the user wants two ranges compared against each other -> use
      `compare_metric_periods` instead.

    Privacy note: this server and its SQLite file are entirely local, but
    the data returned by this tool becomes part of the conversation sent
    to whatever model the calling client is configured with. If that
    model runs in the cloud rather than on your machine, treat this the
    same as pasting the data into a chat with that provider.

    Args:
        metric: One of steps, sleep_hours, resting_heart_rate, weight_kg,
            workout_minutes, mood, water_ml, heart_rate, hrv_ms.
        start_date: First day to include, YYYY-MM-DD. Defaults to 90 days
            before end_date.
        end_date: Last day to include, YYYY-MM-DD. Defaults to today.
        device_model: Exact device_model as shown by read_measurements
            (e.g. "Watch6,2"). Uses only days whose value rests entirely on
            that model; see `device_filter` for what was excluded. This does
            not establish sensor accuracy. Omit for all devices.
    """
    try:
        start, end = resolve_range(start_date, end_date, default_days=90)
    except ValueError as exc:
        raise _tool_error(ERR_INVALID_RANGE, str(exc)) from exc
    if device_model is not None and not device_model.strip():
        raise _tool_error(ERR_INVALID_FIELD, "device_model must be a non-empty model identifier, or omitted.")
    algorithm = _hrv_algorithm_for(metric, [(start, end)])
    series = _fetch_metric_series(metric, start, end)
    device_filter = None
    summaries = None
    if device_model is not None:
        unfiltered = series
        # _fetch_metric_series has already refused unknown and private metrics.
        try:
            with _readonly_connection(HEALTH_DB_PATH) as conn:
                found = device_day_attribution(conn, metric, start, end, device_model.strip())
                eligible = found.pop("eligible_days")
                summaries = [projected_source_summary(conn, metric, start, end, eligible)]
        except db_error_types() as exc:
            _raise_db_error(exc)
        series = [p for p in unfiltered if p.day.isoformat() in eligible]
        if algorithm is not None and not series:
            algorithm = None
        device_filter = DeviceFilter(
            device_model=device_model.strip(),
            eligible_days=len(series),
            note=(
                "Only days resting entirely on this device model are used. This is not sensor validation "
                "or cross-device calibration."
                if series
                else "No day in this range rests entirely on this device model, so no device-specific baseline "
                "was computed."
            ),
            **found,
        )
    stats = _baseline_stats(series)
    evidence = Evidence(**build_evidence(series, start, end))
    (provenance,) = _provenance_for([(metric, start, end)])
    covariates = _fetch_covariates(start, end)
    assessment = assess_baseline(
        metric,
        series,
        start,
        end,
        effect=stats.model_dump(),
        provenance=SourceSummary.from_mapping(summaries[0]) if summaries else provenance,
        covariates=covariates,
    )
    if summaries:
        assessment = cap_filtered(
            assessment,
            assess_baseline(metric, unfiltered, start, end, provenance=provenance, covariates=covariates),
        )
    return GetBaselineResult(
        device_filter=device_filter,
        metric=metric,
        hrv_algorithm=algorithm,
        range=DateRange(start_date=start.isoformat(), end_date=end.isoformat()),
        baseline=stats,
        claim=_claim_evidence(assessment, evidence),
        evidence=evidence,
        data_health=_data_health(evidence, assessment.decision, metric=metric, source_summaries=summaries),
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Detect metric anomalies",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
def detect_metric_anomalies(
    metric: str, start_date: str | None = None, end_date: str | None = None, threshold: float = 3.5
) -> DetectAnomaliesResult:
    """
    Flag days where one metric deviated sharply from its own baseline over
    the window, using a median/MAD-based modified z-score rather than a
    mean/stdev z-score — more robust for short, noisy personal-health
    series, where the mean/stdev version is easily dragged around by the
    very outliers it's supposed to catch. An empty result only means
    "nothing unusual" when `claim.decision` (and `data_health`) says the
    data supports it — tier "insufficient" means say the detector couldn't
    score the series, not that it's clean.

    Do not use this tool when:
    - the user wants a general sense of what's typical, with no interest
      in flagging specific days -> use `get_baseline` instead.
    - the user asks about a steady increase/decrease over time rather
      than isolated spikes/dips -> use `calculate_metric_trend` instead.
    - the user already has one specific date in mind and wants the full
      "why" behind it (baseline, anomaly, trend, and correlations
      together) -> use `explain_metric_change` instead.

    Privacy note: this server and its SQLite file are entirely local, but
    the data returned by this tool becomes part of the conversation sent
    to whatever model the calling client is configured with. If that
    model runs in the cloud rather than on your machine, treat this the
    same as pasting the data into a chat with that provider.

    Args:
        metric: One of steps, sleep_hours, resting_heart_rate, weight_kg,
            workout_minutes, mood, water_ml, heart_rate, hrv_ms.
        start_date: First day to include, formatted YYYY-MM-DD.
            Defaults to 90 days before end_date.
        end_date: Last day to include, formatted YYYY-MM-DD. Defaults to today.
        threshold: Modified z-score cutoff. 3.5 (the default, Iglewicz &
            Hoaglin's standard value) flags only clear outliers; lower it
            (e.g. 2.5) to see more borderline days.
    """
    try:
        start, end = resolve_range(start_date, end_date, default_days=90)
    except ValueError as exc:
        raise _tool_error(ERR_INVALID_RANGE, str(exc)) from exc
    algorithm = _hrv_algorithm_for(metric, [(start, end)])
    series = _fetch_metric_series(metric, start, end)
    anomalies = detect_anomalies(series, threshold=threshold)
    (provenance,) = _provenance_for([(metric, start, end)])
    assessment = assess_anomaly(
        metric,
        series,
        start,
        end,
        effect={"n_anomalies": len(anomalies), "threshold": threshold},
        provenance=provenance,
    )
    evidence = Evidence(**build_evidence(series, start, end))
    return DetectAnomaliesResult(
        metric=metric,
        hrv_algorithm=algorithm,
        range=DateRange(start_date=start.isoformat(), end_date=end.isoformat()),
        threshold=threshold,
        anomalies=[AnomalyPoint(**a) for a in anomalies],
        evidence=evidence,
        claim=_claim_evidence(assessment, evidence),
        data_health=_data_health(evidence, assessment.decision, metric=metric),
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Calculate metric trend",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
def calculate_metric_trend(
    metric: str, start_date: str | None = None, end_date: str | None = None
) -> CalculateTrendResult:
    """
    Fit a simple straight-line trend to one metric over a window and
    report its direction, slope (change per day), and r_squared (how well
    a straight line actually fits — low r_squared means "noisy," not
    "flat"; "insufficient_data" below 3 points). A low evidence.coverage_ratio
    or `claim.decision`/`data_health` means flag the fit as sparse rather
    than stating the slope as complete.

    Use this tool when the user asks whether one metric is trending
    up/down/flat over a continuous window.

    Do not use this tool when:
    - the user wants two specific, separately-defined ranges compared,
      rather than a single continuous slope -> use `compare_metric_periods`
      instead.
    - the user asks what's typical/normal rather than direction -> use
      `get_baseline` instead.
    - the user asks about isolated unusual days rather than overall
      direction -> use `detect_metric_anomalies` instead.

    Privacy note: this server and its SQLite file are entirely local, but
    the data returned by this tool becomes part of the conversation sent
    to whatever model the calling client is configured with. If that
    model runs in the cloud rather than on your machine, treat this the
    same as pasting the data into a chat with that provider.

    Args:
        metric: One of steps, sleep_hours, resting_heart_rate, weight_kg,
            workout_minutes, mood, water_ml, heart_rate, hrv_ms.
        start_date: First day to include, YYYY-MM-DD. Defaults to 30 days
            before end_date.
        end_date: Last day to include, YYYY-MM-DD. Defaults to today.
    """
    try:
        start, end = resolve_range(start_date, end_date, default_days=30)
    except ValueError as exc:
        raise _tool_error(ERR_INVALID_RANGE, str(exc)) from exc
    algorithm = _hrv_algorithm_for(metric, [(start, end)])
    series = _fetch_metric_series(metric, start, end)
    trend = _trend_stats(series)
    (provenance,) = _provenance_for([(metric, start, end)])
    assessment = assess_trend(
        metric,
        series,
        start,
        end,
        effect=trend.model_dump(),
        provenance=provenance,
        covariates=_fetch_covariates(start, end),
    )
    evidence = Evidence(**build_evidence(series, start, end))
    return CalculateTrendResult(
        metric=metric,
        hrv_algorithm=algorithm,
        range=DateRange(start_date=start.isoformat(), end_date=end.isoformat()),
        trend=trend,
        evidence=evidence,
        claim=_claim_evidence(assessment, evidence),
        data_health=_data_health(evidence, assessment.decision, metric=metric),
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Compare two periods",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
def compare_metric_periods(
    metric: str,
    period_a_start: str,
    period_a_end: str,
    period_b_start: str,
    period_b_end: str,
) -> ComparePeriodsResult:
    """
    Compare one metric's average between two date ranges — e.g. "this
    month vs. last month" or "since starting a new medication vs. before."
    The two ranges may be any length and need not be adjacent or equal in
    size; each is summarized with its own baseline first. Read
    `claim.decision`/`data_health` before reporting — must_state has to be
    mentioned, and claim.evidence_a/evidence_b can disagree sharply between
    the two periods. delta/pct_change are null if either has no data.

    Do not use this tool when:
    - there's only one continuous window and the question is about
      direction over time, not two discrete ranges -> use
      `calculate_metric_trend` instead.
    - the user wants "what's normal" for a single window, not a
      before/after comparison -> use `get_baseline` instead.

    Privacy note: this server and its SQLite file are entirely local, but
    the data returned by this tool becomes part of the conversation sent
    to whatever model the calling client is configured with. If that
    model runs in the cloud rather than on your machine, treat this the
    same as pasting the data into a chat with that provider.

    Args:
        metric: One of steps, sleep_hours, resting_heart_rate, weight_kg,
            workout_minutes, mood, water_ml, heart_rate, hrv_ms.
        period_a_start, period_a_end: The "current"/later period, YYYY-MM-DD.
        period_b_start, period_b_end: The period it's compared against, YYYY-MM-DD.
    """
    try:
        start_a, end_a = resolve_range(period_a_start, period_a_end, default_days=0)
        start_b, end_b = resolve_range(period_b_start, period_b_end, default_days=0)
    except ValueError as exc:
        raise _tool_error(ERR_INVALID_RANGE, str(exc)) from exc
    # Checked across both periods together: SDNN in one period and RMSSD in the other is each consistent on its
    # own, and comparing them would still compare two different statistics.
    algorithm = _hrv_algorithm_for(metric, [(start_a, end_a), (start_b, end_b)])
    series_a = _fetch_metric_series(metric, start_a, end_a)
    series_b = _fetch_metric_series(metric, start_b, end_b)
    result = compare_periods(series_a, series_b)
    provenance_a, provenance_b = _provenance_for([(metric, start_a, end_a), (metric, start_b, end_b)])
    assessment = assess_window_comparison(
        metric,
        series_a,
        (start_a, end_a),
        series_b,
        (start_b, end_b),
        effect={"delta": result["delta"], "pct_change": result["pct_change"]},
        provenance_a=provenance_a,
        provenance_b=provenance_b,
        # Fetched per period and joined: each period is then cut out again by its own date range.
        covariates={
            m: points + other
            for (m, points), other in zip(
                _fetch_covariates(start_a, end_a).items(), _fetch_covariates(start_b, end_b).values(), strict=True
            )
        },
    )
    claim = _claim_evidence_comparative(
        assessment,
        Evidence(**build_evidence(series_a, start_a, end_a)),
        Evidence(**build_evidence(series_b, start_b, end_b)),
    )
    return ComparePeriodsResult(
        metric=metric,
        hrv_algorithm=algorithm,
        period_a=DateRange(start_date=start_a.isoformat(), end_date=end_a.isoformat()),
        period_b=DateRange(start_date=start_b.isoformat(), end_date=end_b.isoformat()),
        period_a_stats=BaselineStats(**result["period_a"]),
        period_b_stats=BaselineStats(**result["period_b"]),
        delta=result["delta"],
        pct_change=result["pct_change"],
        claim=claim,
        period_a_evidence=claim.evidence_a,
        period_b_evidence=claim.evidence_b,
        data_health=_data_health([claim.evidence_a, claim.evidence_b], assessment.decision, metric=metric),
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Find correlation between two metrics",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
def find_metric_correlation(
    metric_a: str,
    metric_b: str,
    start_date: str | None = None,
    end_date: str | None = None,
    lag_days: int = 0,
) -> CorrelationResult:
    """
    Compute the Pearson correlation between two metrics over the same
    window, joined by date. Correlation, not causation: a strong r just
    means the two moved together, not that one caused the other.
    A question phrased causally ("does my sleep affect my mood?") still
    gets only this association. The result does not show that one metric
    affects or causes the other, so report r, n and the wording the claim
    allows, and say nothing stronger.

    Use this tool when the user names or implies two different metrics and
    asks whether they move together.

    Do not use this tool when:
    - only one metric is in question -> use `get_baseline`,
      `calculate_metric_trend`, or `detect_metric_anomalies` instead,
      depending on what's being asked about that one metric.
    - the question is why one metric looked the way it did on a specific
      date -> use `explain_metric_change`, which already reports the
      other metrics that correlate with it.
    - the question is whether one metric differs between two time periods
      (e.g. before vs. after a date) -> use `compare_metric_periods`.

    Reading the result: report what was observed (r, n, and how many days
    of each metric were present) separately from what may be claimed
    about it. Read claim.decision before reporting r. Its tier
    (insufficient, suggestive, detectable_not_meaningful or supported) is
    the strongest wording allowed, and a high r from a thin or gappy
    sample is capped there, not in r itself, so never judge a correlation
    from r alone. claim.decision.template is a sentence frame, not
    finished text: replace "..." with the finding, and {limiting_factors}
    with the must_state entries put into plain words. Those entries are
    codes, not sentences (practical_not_evaluated, for example, means that
    whether the difference matters in practice was not checked), so do not
    quote a code to the user. When data_health is not VALID, say why.

    Privacy note: this server and its SQLite file are entirely local, but
    the data returned by this tool becomes part of the conversation sent
    to whatever model the calling client is configured with. If that
    model runs in the cloud rather than on your machine, treat this the
    same as pasting the data into a chat with that provider.

    Args:
        metric_a, metric_b: Any two of steps, sleep_hours,
            resting_heart_rate, weight_kg, workout_minutes, mood, water_ml, heart_rate, hrv_ms.
        start_date: First day to include, formatted YYYY-MM-DD.
            Defaults to 90 days before end_date.
        end_date: Last day to include, formatted YYYY-MM-DD. Defaults to today.
        lag_days: Shift metric_b this many days later before joining — 1
            tests whether metric_a today predicts metric_b tomorrow. 0
            (default) compares same-day values.
    """
    try:
        start, end = resolve_range(start_date, end_date, default_days=90)
    except ValueError as exc:
        raise _tool_error(ERR_INVALID_RANGE, str(exc)) from exc
    if abs(lag_days) > MAX_RANGE_DAYS:
        raise _tool_error(ERR_INVALID_RANGE, f"lag_days must be between -{MAX_RANGE_DAYS} and {MAX_RANGE_DAYS}.")
    algorithm = _hrv_algorithm_for(metric_a, [(start, end)]) or _hrv_algorithm_for(metric_b, [(start, end)])
    series_a = _fetch_metric_series(metric_a, start, end)
    series_b = _fetch_metric_series(metric_b, start, end)
    result = find_correlations(series_a, series_b, lag_days=lag_days)
    provenance_a, provenance_b = _provenance_for([(metric_a, start, end), (metric_b, start, end)])
    assessment = assess_correlation(
        metric_a,
        series_a,
        metric_b,
        series_b,
        start,
        end,
        lag_days=lag_days,
        effect={"r": result["r"], "n": result["n"], "lag_days": lag_days},
        provenance_a=provenance_a,
        provenance_b=provenance_b,
        covariates=_fetch_covariates(start, end),
    )
    evidence_a = Evidence(**build_evidence(series_a, start, end))
    evidence_b = Evidence(**build_evidence(series_b, start, end))
    return CorrelationResult(
        metric_a=metric_a,
        metric_b=metric_b,
        hrv_algorithm=algorithm,
        **result,
        **_migrated_claim_fields_comparative(assessment, evidence_a, evidence_b),
        data_health=_data_health([evidence_a, evidence_b], assessment.decision, metric=[metric_a, metric_b]),
    )


# ---------------------------------------------------------------------------
# Layer 3: Personal intelligence
# ---------------------------------------------------------------------------
#
# These compose the Layer-2 functions above rather than calling any LLM
# themselves — each returns structured facts (numbers, flags, short plain
# strings), never generated prose. Turning those facts into a narrative
# answer is left to whichever model is calling this server: an MCP tool
# that phoned out to an LLM internally would double the latency and cost of
# every call, and would need its own API key/network access, undermining
# the fully-local, single-model design the rest of this server relies on.
# get_health_summary, get_behavior_patterns, and get_personal_baseline
# (percentile-flavored framing of get_baseline) are natural next additions
# in this same style: fetch via _fetch_metric_series, compute via
# analytics.py, return facts.


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get recent changes",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
def get_recent_changes(days: int = 7) -> GetRecentChangesResult:
    """
    Scan every (non-private) metric for what's changed lately: a recent
    period vs. the four-times-as-long period before it (period-over-period
    shift), any anomalies inside the recent period, and a trend over it.
    The single best tool to start a "how have I been doing?" conversation
    with — it does the scanning across all metrics that would otherwise
    take one get_baseline/detect_metric_anomalies/calculate_metric_trend
    call per metric. Only notable findings are included (reports signal, not
    a status page). Each change carries its own `claim`/`evidence` — don't
    state it as plain fact when evidence.confidence is "moderate"/"low".
    Check `data_health` too.

    Do not use this tool when:
    - the user already named a specific metric and wants the full
      why-bundle for it (value, baseline, anomaly flag, trend, correlated
      metrics) -> use `explain_metric_change` instead.

    Privacy note: this server and its SQLite file are entirely local, but
    the data returned by this tool becomes part of the conversation sent
    to whatever model the calling client is configured with. If that
    model runs in the cloud rather than on your machine, treat this the
    same as pasting the data into a chat with that provider.

    Args:
        days: Length of the "recent" window in days (default 7). The
            comparison baseline is the 4x-as-long period immediately
            before it, so a 7-day recent window compares against the
            preceding 28 days.
    """
    if not 2 <= days <= MAX_RANGE_DAYS:
        raise _tool_error(ERR_INVALID_RANGE, f"days must be between 2 and {MAX_RANGE_DAYS}.")
    end = date_type.today()
    recent_start = end - timedelta(days=days)
    baseline_start = recent_start - timedelta(days=days * 4)
    baseline_end = recent_start - timedelta(days=1)

    changes: list[ChangeNote] = []
    metric_evidences: list[Evidence] = []
    metrics = [metric for metric in METRIC_COLUMNS if metric not in PRIVATE_FIELDS]
    # One read for every metric over the baseline and recent windows (they are adjacent), split by day below:
    # 18 separate reads each re-ran the schema bootstrap, which was ~80% of this tool's time.
    # Source provenance for both windows of every metric is read on that same connection (see _provenance_for).
    # A metric whose values over the two windows mix measurement algorithms (hrv_ms as SDNN and RMSSD) is left
    # out of the scan, never computed on, and listed in incompatible_metrics instead.
    window_series, window_provenance, compatibility = _read_metrics_series(
        metrics,
        baseline_start,
        end,
        [(m, recent_start, end) for m in metrics] + [(m, baseline_start, baseline_end) for m in metrics],
        incompatible="drop",
    )
    recent_provenance = dict(zip(metrics, window_provenance[: len(metrics)], strict=True))
    baseline_provenance = dict(zip(metrics, window_provenance[len(metrics) :], strict=True))
    incompatible_metrics = [c for c in compatibility.values() if not c.compatible]
    for metric in metrics:
        if metric not in window_series:
            continue
        found_compat = compatibility.get(metric)
        algorithm = found_compat.hrv_algorithms[0] if found_compat and found_compat.hrv_algorithms else None
        recent_series = [point for point in window_series[metric] if point.day >= recent_start]
        baseline_series = [point for point in window_series[metric] if point.day <= baseline_end]
        # One evidence object per metric, over the full window this metric's
        # notes below are drawn from (baseline period + recent period), so a
        # "shift"/"anomaly"/"trend" note is never reported without the
        # coverage it's based on — a >=15% shift built on a mostly-empty
        # baseline period is exactly the kind of false-confidence claim this
        # tool exists to avoid.
        metric_evidence = Evidence(**build_evidence(baseline_series + recent_series, baseline_start, end))
        if metric_evidence.observed_days:
            metric_evidences.append(metric_evidence)

        comparison = compare_periods(recent_series, baseline_series)
        if comparison["pct_change"] is not None and abs(comparison["pct_change"]) >= 15:
            direction = "up" if comparison["pct_change"] > 0 else "down"
            shift_claim = assess_window_comparison(
                metric,
                recent_series,
                (recent_start, end),
                baseline_series,
                (baseline_start, baseline_end),
                effect={"delta": comparison["delta"], "pct_change": comparison["pct_change"]},
                provenance_a=recent_provenance[metric],
                provenance_b=baseline_provenance[metric],
                covariates=window_series,
            )
            changes.append(
                ChangeNote(
                    metric=metric,
                    kind="shift",
                    hrv_algorithm=algorithm,
                    detail=(
                        f"{metric} is {direction} {abs(comparison['pct_change'])}% over the last {days} days "
                        f"(avg {comparison['period_a']['mean']}) vs. the {days * 4} days before that "
                        f"(avg {comparison['period_b']['mean']})."
                    ),
                    evidence=metric_evidence,
                    claim=_claim_evidence(shift_claim, metric_evidence),
                )
            )

        recent_anomalies = detect_anomalies(recent_series)
        anomaly_claim = (
            assess_anomaly(
                metric,
                recent_series,
                recent_start,
                end,
                effect={"n_anomalies": len(recent_anomalies)},
                provenance=recent_provenance[metric],
            )
            if recent_anomalies
            else None
        )
        for anomaly in recent_anomalies:
            changes.append(
                ChangeNote(
                    metric=metric,
                    kind="anomaly",
                    hrv_algorithm=algorithm,
                    detail=(
                        f"{metric} on {anomaly['date']} was {anomaly['value']} "
                        f"({anomaly['direction']} the recent median, "
                        f"modified z-score {anomaly['modified_z_score']})."
                    ),
                    evidence=metric_evidence,
                    claim=_claim_evidence(anomaly_claim, metric_evidence),  # type: ignore
                )
            )

        trend = calculate_trend(recent_series)
        if trend["direction"] not in ("flat", "insufficient_data") and (trend["r_squared"] or 0) >= 0.3:
            trend_claim = assess_trend(
                metric,
                recent_series,
                recent_start,
                end,
                effect=dict(trend),
                provenance=recent_provenance[metric],
                covariates=window_series,
            )
            changes.append(
                ChangeNote(
                    metric=metric,
                    kind="trend",
                    hrv_algorithm=algorithm,
                    detail=f"{metric} has been {trend['direction']} over the last {days} days "
                    f"({trend['slope_per_day']:+g}/day, r²={trend['r_squared']}).",
                    evidence=metric_evidence,
                    claim=_claim_evidence(trend_claim, metric_evidence),
                )
            )

    return GetRecentChangesResult(
        recent_range=DateRange(start_date=recent_start.isoformat(), end_date=end.isoformat()),
        baseline_range=DateRange(start_date=baseline_start.isoformat(), end_date=baseline_end.isoformat()),
        changes=changes,
        incompatible_metrics=incompatible_metrics,
        data_health=_data_health(metric_evidences or [Evidence(**build_evidence([], baseline_start, end))]),
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Explain a metric change",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
def explain_metric_change(metric: str, date: str) -> ExplainMetricChangeResult:
    """
    Build an evidence bundle for "why did my <metric> look like that on
    <date>?": that day's value against a 90-day baseline, whether it
    qualifies as an anomaly, the trend leading into it, and any other
    metric that correlates with it strongly enough to be worth mentioning.
    Returns facts, not an explanation — turning "sleep was 2.6 stdev below
    baseline and resting heart rate correlates at r=0.71" into an actual
    answer for the person is what the calling model should do with these
    facts, not something this tool guesses at itself. Use `overall_decision`
    (weakest-of-N over the baseline, trend and every correlation) to decide
    what to report/caveat, not the individual claim/evidence fields.
    "narrative_facts" restates the bundle in plain English but does not
    hedge on coverage itself; check `data_health` too.

    Do not use this tool when:
    - scanning across many metrics for what changed lately, without a
      specific metric/date in mind -> use `get_recent_changes` instead.
    - you only need one piece of this bundle (just the baseline, just the
      trend, just anomalies, or just a correlation) rather than the full
      why-explanation -> use `get_baseline`, `calculate_metric_trend`,
      `detect_metric_anomalies`, or `find_metric_correlation` directly
      instead.

    Privacy note: this server and its SQLite file are entirely local, but
    the data returned by this tool becomes part of the conversation sent
    to whatever model the calling client is configured with. If that
    model runs in the cloud rather than on your machine, treat this the
    same as pasting the data into a chat with that provider.

    Args:
        metric: One of steps, sleep_hours, resting_heart_rate, weight_kg,
            workout_minutes, mood, water_ml, heart_rate, hrv_ms.
        date: The day to explain, formatted YYYY-MM-DD.
    """
    try:
        target_day = parse_date(date, "date")
    except ValueError as exc:
        raise _tool_error(ERR_INVALID_DATE, str(exc)) from exc

    baseline_start = target_day - timedelta(days=90)
    # The 30-day trend window lies inside this one, so one check covers every series of `metric` used below.
    algorithm = _hrv_algorithm_for(metric, [(baseline_start, target_day)])
    series = _fetch_metric_series(metric, baseline_start, target_day)
    stats = compute_baseline(series)
    target_point = next((p for p in series if p.day == target_day), None)
    value = target_point.value if target_point else None

    anomalies = detect_anomalies(series)
    matching_anomaly = next((a for a in anomalies if a["date"] == target_day.isoformat()), None)

    trend_start = target_day - timedelta(days=30)
    trend_series = _fetch_metric_series(metric, trend_start, target_day)
    trend = calculate_trend(trend_series)

    conflicting_days = 0
    try:
        with _readonly_connection(HEALTH_DB_PATH) as conn:
            conflicting_days = count_source_conflicts(conn, metric, trend_start, target_day)
    except db_error_types() as exc:
        logger.error("Database error counting source conflicts for %s: %s", metric, exc)

    # Source provenance of the metric over the 90-day (baseline/anomaly/correlation) and 30-day (trend) windows.
    baseline_provenance, trend_provenance = _provenance_for(
        [(metric, baseline_start, target_day), (metric, trend_start, target_day)]
    )

    covariates = _fetch_covariates(baseline_start, target_day)
    correlated: list[CorrelationResult] = []
    # Paired with `correlated` positionally (before the top-5 truncation below) so the composite
    # decision below can be built from exactly the correlations actually surfaced to the caller.
    correlation_assessments: list[Assessment] = []
    incompatible_metrics: list[StatisticCompatibility] = []
    for other in METRIC_COLUMNS:
        if other == metric or other in PRIVATE_FIELDS:
            continue
        try:
            other_algorithm = _hrv_algorithm_for(other, [(baseline_start, target_day)])
        except IncompatibleStatisticsError as exc:
            # Not correlated at all, rather than correlated against values that are not one quantity.
            incompatible_metrics.append(exc.compatibility)
            continue
        other_series = _fetch_metric_series(other, baseline_start, target_day)
        result = find_correlations(series, other_series, lag_days=0)
        if result["r"] is not None and abs(result["r"]) >= 0.5:
            (other_provenance,) = _provenance_for([(other, baseline_start, target_day)])
            corr_assessment = assess_correlation(
                metric,
                series,
                other,
                other_series,
                baseline_start,
                target_day,
                effect={"r": result["r"], "n": result["n"], "lag_days": 0},
                provenance_a=baseline_provenance,
                provenance_b=other_provenance,
                covariates=covariates,
            )
            correlated.append(
                CorrelationResult(
                    metric_a=metric,
                    metric_b=other,
                    hrv_algorithm=algorithm or other_algorithm,
                    **result,
                    **_migrated_claim_fields_comparative(
                        corr_assessment,
                        Evidence(**build_evidence(series, baseline_start, target_day)),
                        Evidence(**build_evidence(other_series, baseline_start, target_day)),
                    ),
                )
            )
            correlation_assessments.append(corr_assessment)
    ranked = sorted(
        zip(correlated, correlation_assessments, strict=True), key=lambda pair: abs(pair[0].r or 0), reverse=True
    )[:5]
    correlated = [c for c, _ in ranked]
    correlation_assessments = [a for _, a in ranked]

    facts: list[str] = []
    if value is None:
        facts.append(f"No {metric} value is logged for {date}.")
    else:
        facts.append(f"{metric} on {date} was {value}.")
    if stats["mean"] is not None:
        facts.append(
            f"Over the preceding 90 days, {metric} averaged {stats['mean']} (median {stats['median']}, n={stats['n']})."
        )
    if matching_anomaly:
        facts.append(
            f"That value is a statistical anomaly: {matching_anomaly['direction']} the 90-day median "
            f"(modified z-score {matching_anomaly['modified_z_score']})."
        )
    if trend["direction"] not in ("flat", "insufficient_data"):
        facts.append(
            f"{metric} had been {trend['direction']} over the 30 days leading up to {date} (r²={trend['r_squared']})."
        )
    for c in correlated:
        facts.append(f"{c.metric_b} correlates with {metric} over this window (r={c.r}, n={c.n}).")
    for skipped in incompatible_metrics:
        facts.append(
            f"{skipped.metric} was not tested for correlation: its values in this window mix measurement "
            f"algorithms ({', '.join(skipped.hrv_algorithms)}) that are not the same statistic."
        )

    if conflicting_days:
        window_days = (target_day - trend_start).days + 1
        facts.append(
            f"{metric} had conflicting values from different sources on {conflicting_days} of the "
            f"{window_days} days in the trend window above, so that trend is less certain than it looks."
        )

    sessions: list[WorkoutSessionRow] = []
    if metric == "workout_minutes":
        try:
            with _readonly_connection(HEALTH_DB_PATH) as conn:
                session_rows = query_workout_sessions(conn, start=date, end=date)
        except db_error_types() as exc:
            logger.error("Database error reading from %s: %s", HEALTH_DB_PATH, exc)
        else:
            # A session's average and maximum heart rate are the heart_rate metric, so they follow its privacy
            # setting. Nulling them here also drops "avg HR" from the narrative below, which skips a null.
            hr_private = "heart_rate" in PRIVATE_FIELDS
            sessions = [
                WorkoutSessionRow(**({**row, "avg_heart_rate": None, "max_heart_rate": None} if hr_private else row))
                for row in session_rows
            ]
            for s in sessions:
                detail = f"Logged workout: {s.activity_type}, {s.duration_minutes} min"
                if s.intensity:
                    detail += f", {s.intensity} intensity"
                if s.avg_heart_rate:
                    detail += f", avg HR {s.avg_heart_rate}"
                facts.append(detail + ".")

    anomaly_assessment = assess_anomaly(
        metric,
        series,
        baseline_start,
        target_day,
        effect={
            "is_anomaly": matching_anomaly is not None,
            "modified_z_score": matching_anomaly["modified_z_score"] if matching_anomaly else None,
        },
        provenance=baseline_provenance,
    )
    trend_assessment = assess_trend(
        metric,
        trend_series,
        trend_start,
        target_day,
        effect=dict(trend),
        provenance=trend_provenance,
        covariates=covariates,
    )
    # The response reports baseline statistics (baseline, narrative_facts), so the baseline is a component of
    # the composite: its coverage/temporal limits must reach overall_decision like every other included claim.
    baseline_assessment = assess_baseline(
        metric,
        series,
        baseline_start,
        target_day,
        effect=dict(stats),
        provenance=baseline_provenance,
        covariates=covariates,
    )
    overall_decision = combine_decisions(
        [
            baseline_assessment.decision,
            anomaly_assessment.decision,
            trend_assessment.decision,
            *(a.decision for a in correlation_assessments),
        ]
    )
    baseline_claim = _claim_evidence(
        baseline_assessment, Evidence(**build_evidence(series, baseline_start, target_day))
    )
    headline_claim = _claim_evidence(anomaly_assessment, Evidence(**build_evidence(series, baseline_start, target_day)))
    trend_claim = _claim_evidence(trend_assessment, Evidence(**build_evidence(trend_series, trend_start, target_day)))
    return ExplainMetricChangeResult(
        metric=metric,
        hrv_algorithm=algorithm,
        incompatible_metrics=incompatible_metrics,
        date=date,
        value=value,
        baseline_range=DateRange(start_date=baseline_start.isoformat(), end_date=target_day.isoformat()),
        baseline=BaselineStats(
            n=int(stats["n"] or 0),
            mean=stats.get("mean"),
            median=stats.get("median"),
            stdev=stats.get("stdev"),
        ),
        is_anomaly=matching_anomaly is not None,
        modified_z_score=matching_anomaly["modified_z_score"] if matching_anomaly else None,
        trend=_trend_stats(trend_series),
        correlated_metrics=correlated,
        sessions=sessions,
        narrative_facts=facts,
        baseline_claim=baseline_claim,
        headline_claim=headline_claim,
        trend_claim=trend_claim,
        conflicting_days=conflicting_days,
        overall_decision=ClaimDecisionOut(**overall_decision.to_mcp()),
        data_health=_data_health([baseline_claim.evidence, trend_claim.evidence], overall_decision, metric=metric),
    )


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------
#
# Unlike the tools above, resources are read-only, side-effect-free, and
# addressed by URI rather than invoked with arguments — the right shape for
# reference data a client might want to read once and cache (the metric
# schema) or fetch directly by a known key (a specific day), rather than
# something that needs a tool call's request/response semantics.


@mcp.resource(
    "health://metrics/schema",
    name="Metric schema",
    description=(
        "The full set of metrics this server tracks, with each one's valid "
        "range (see logic.METRIC_BOUNDS) and whether it's currently "
        "configured as private (see HEALTH_PRIVATE_FIELDS). Read this to "
        "see accepted ranges up front, instead of discovering them one at "
        "a time from log_daily_metric's invalid_metric_value errors."
    ),
    mime_type="application/json",
)
def metrics_schema() -> list[dict]:
    return [
        MetricDefinition(name=name, min=low, max=high, label=label, private=name in PRIVATE_FIELDS).model_dump()
        for name, (low, high, label) in METRIC_BOUNDS.items()
    ]


@mcp.resource(
    "health://day/{date}",
    name="Single day snapshot",
    description=(
        "Read-only snapshot of one day's metrics, addressed directly by "
        "date (YYYY-MM-DD) instead of a tool call. Equivalent to "
        "read_health_data with start_date == end_date == date, including "
        "the same field-level privacy redaction — a date with no data at "
        "all still resolves, just with every field null, rather than "
        "erroring."
    ),
    mime_type="application/json",
)
def day_snapshot(date: str) -> dict:
    try:
        day = parse_date(date, "date")
    except ValueError as exc:
        raise ResourceError(str(exc)) from exc

    try:
        with _readonly_connection(HEALTH_DB_PATH) as conn:
            rows = daily_metrics_wide(conn, METRIC_COLUMNS, day.isoformat(), day.isoformat())
            row = rows[0] if rows else None
    except db_error_types() as exc:
        logger.error("Database error reading %s: %s", HEALTH_DB_PATH, exc)
        raise ResourceError("Could not read the health database. Try again, or re-run init_db.py.") from exc

    if row is None:
        return DailyMetricsRow(date=day.isoformat()).model_dump()
    return DailyMetricsRow(**_redact_private_fields(row)).model_dump()


@mcp.prompt(
    name="weekly_health_review",
    description="Guided prompt for an AI assistant to conduct a comprehensive weekly health and recovery review.",
)
def weekly_health_review(lookback_days: int = 7) -> str:
    """Prompt for conducting a multi-metric health and recovery review."""
    return (
        f"Please perform a thorough review of my health and wellness metrics over the past {lookback_days} days.\n\n"
        "Instructions for the assistant:\n"
        "1. Check data currency and health status first (`get_data_status`).\n"
        f"2. Inspect recent changes across all metrics over the last {lookback_days} days (`get_recent_changes`).\n"
        "3. Review sleep duration/consistency, resting heart rate, and HRV trends relative to baselines\n"
        "   (`get_baseline`).\n"
        "4. Check for any detected anomalies or significant deviations (`detect_metric_anomalies`).\n"
        "5. If conflicting data sources are present, check provenance (`get_metric_provenance`).\n"
        "6. Provide a clear summary highlighting key wins, recovery status, and notable changes. "
        "Strictly adhere to evidence tiers: state correlations as associations rather than causal facts, "
        "and mention any data caveats."
    )


@mcp.prompt(
    name="doctor_visit_prep",
    description="Prepare an objective, data-backed summary of vitals, sleep, and activity for a doctor consultation.",
)
def doctor_visit_prep(lookback_days: int = 30) -> str:
    """Prompt for preparing a clinical consultation briefing from personal health data."""
    return (
        f"I have an upcoming doctor consultation. Please prepare an objective, factual summary of my health data "
        f"over the past {lookback_days} days to help guide our discussion.\n\n"
        "Instructions for the assistant:\n"
        "1. Summarize key physiological vitals: resting heart rate, HRV trends, and blood pressure measurements "
        "(if logged).\n"
        "2. Detail sleep metrics: average duration, variability, and any significant deficits.\n"
        "3. Detail physical activity and workout sessions (`read_workout_sessions`).\n"
        "4. List any anomalies or notable changes that deviated from typical baseline ranges.\n"
        "5. Clearly format the output with bullet points suitable for a quick review with a clinician.\n"
        "6. Include a clear disclaimer stating that this summary is derived from personal wearable/self-tracking "
        "data and is intended to inform the discussion, not to diagnose or provide medical advice."
    )


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quantified-self-mcp",
        description=(
            "Quantified Self MCP Server: A local-first Model Context Protocol (MCP) server "
            "connecting AI assistants to personal health history with privacy, statistical evidence, "
            "and provenance."
        ),
    )
    parser.add_argument(
        "-v",
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="Show program's version number and exit.",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help=(
            "Transport protocol to use (default: stdio). HTTP starts only with --transport http and requires "
            f"a bearer token in {HTTP_BEARER_TOKEN_ENV}."
        ),
    )
    parser.add_argument(
        "--port",
        "-p",
        type=int,
        default=None,
        help="Port for --transport http (overrides the PORT environment variable).",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Bind address for --transport http (defaults to FASTMCP_HOST or loopback 127.0.0.1).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    # If invoked inside a test runner (e.g. pytest) without explicit args,
    # avoid reading pytest's own command-line arguments.
    if argv is None:
        if "pytest" in sys.modules and (
            Path(sys.argv[0]).name.startswith("pytest") or Path(sys.argv[0]).parent.name == "pytest"
        ):
            argv = []
        else:
            argv = sys.argv[1:]

    # Support bare 'help' and 'version' commands without dashes
    normalized_argv = list(argv)
    if normalized_argv == ["help"]:
        normalized_argv = ["--help"]
    elif normalized_argv == ["version"]:
        normalized_argv = ["--version"]

    parser = build_parser()
    args = parser.parse_args(normalized_argv)

    # HTTP is opt-in (SEC-027): no environment variable selects it. PORT, FASTMCP_HOST and FASTMCP_TRANSPORT
    # are all ignored for that choice, which is why stdio is passed to mcp.run() explicitly below.
    if args.transport == "http":
        port_str = str(args.port) if args.port is not None else os.environ.get("PORT")
        if port_str is None:
            parser.error("--transport http requires --port or PORT environment variable")
        try:
            port = int(port_str)
        except ValueError:
            port = 0
        if not 0 < port < 65536:
            parser.error("the HTTP port must be a number from 1 to 65535")
        if args.host:
            fastmcp_settings.host = args.host
        # Authentication (SEC-019) and Host/Origin validation (DNS-rebinding protection) are checked here so
        # that bad configuration stops start-up before anything listens.
        try:
            bearer_token_from_env()
        except ValueError as exc:
            parser.error(str(exc))
        # Host/Origin validation (DNS-rebinding protection). A bad allowlist stops start-up here, before
        # anything listens, rather than being dropped.
        try:
            allowlists = http_allowlists_from_env()
        except ValueError as exc:
            parser.error(str(exc))
        if fastmcp_settings.host not in _LOOPBACK_HOSTS:
            logger.warning(
                "HTTP transport is listening on %s:%s without TLS: the bearer token and your health data "
                "cross the network unencrypted. Set FASTMCP_HOST=127.0.0.1, or put a TLS-terminating "
                "proxy in front and block direct access to this port. Requests are "
                "refused (403) unless their Host is localhost, 127.0.0.1, ::1 or a name listed in %s "
                "(currently: %s).",
                fastmcp_settings.host,
                port,
                HTTP_ALLOWED_HOSTS_ENV,
                ", ".join(sorted(allowlists[0] - _DEFAULT_HTTP_ALLOWED_HOSTS)) or "none",
            )
        mcp.run(
            transport="http",
            port=port,
            middleware=[Middleware(HttpHostOriginGuard, allowlists=allowlists)],
            host_origin_protection=False,
        )
    else:
        if args.port is not None or args.host is not None:
            parser.error("--port and --host only apply with --transport http")
        if "PORT" in os.environ:
            logger.warning("PORT is set but ignored: serving stdio. HTTP requires --transport http.")
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
