"""
init_db.py
==========
Initializes the local SQLite database used by the Quantified Self MCP
server (server.py), from a health-data export file.

Usage:
    python init_db.py path/to/health.csv
    python init_db.py path/to/export.xml            # Apple Health export
    python init_db.py path/to/health.csv --source csv
    python init_db.py path/to/export.xml --report    # print a full import report

By default the source format is guessed from the file extension (--source
auto, the default: .xml -> apple-health, anything else -> this project's
own csv format below) — pass --source explicitly to override that guess.
See import_adapters.py to add support for another export format; adding
one there is all that's needed; nothing below has to change.

By default the database is created at data/health.db next to this script
if that's writable, or wherever the HEALTH_DB_PATH environment variable
points (the same variable server.py reads, so both agree on the location
automatically). If data/ next to this script isn't writable — the usual
case for a system-wide `pip install`, where this script lives inside
site-packages — it falls back to a per-user data directory instead (see
logic.default_data_dir). Pass --db-path to override any of this for a
single run.

Required CSV columns (header names are matched case-insensitively):
    date

The original columns (steps, sleep_hours, resting_heart_rate) and the
newer ones (weight_kg, workout_minutes, mood, water_ml, heart_rate,
hrv_ms) are all read only if present in a given CSV's header — this is
what makes the incremental update described below work for any of them,
not just the newer ones.

Besides the exact column names above, a handful of common alternate
spellings (e.g. "step_count" or "hr") are also recognized automatically —
see COLUMN_ALIASES below for the full list. If your CSV uses a header
that isn't one of those either (e.g. "Daily Steps" instead of "steps"),
pass --map COLUMN=HEADER instead of renaming columns yourself:
    python init_db.py health.csv --map date=Date --map steps="Daily Steps"

Dates should be YYYY-MM-DD; MM/DD/YYYY is also accepted. Numbers may
include "$" and "," (stripped automatically, kept for consistency with
the shared parsing helpers).

Re-running upserts by date, so it's safe to re-run as you add more days —
or to add a column later: a CSV with only date and weight_kg, say, updates
just that column and leaves steps/sleep_hours/etc. for that date
untouched, rather than blanking them out. Under the hood this now means
each date/metric this import touches has its prior measurements rows (if
any, tagged with this run's importer) replaced rather than added to, so
re-running an unchanged source file never double-counts a "sum" metric
like steps. Pass --replace to clear out *all* of this importer's
previously loaded data first instead, rather than just the dates/metrics
present in this run (useful if the source file has since dropped some
dates) — never touches data from log_daily_metric/log_measurement or a
different importer. Rows with a problem (bad date, non-numeric value,
etc.) are skipped with a warning rather than aborting the whole import —
the final line printed always tells you how many rows loaded vs. were
skipped. All of this applies equally to non-CSV sources (see
import_adapters.py); only the parsing of the source file itself differs.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from import_adapters import ADAPTERS, AdaptedImport, RowError, detect_adapter
from ingest import normalize_batch
from logic import (
    DEMO_SOURCE_FILE,
    connect_writable,
    dataset_coverage,
    default_data_dir,
    ensure_schema,
    has_recorded_data,
    import_measurements,
    is_demo_only,
    measurement_rows_from_daily,
    readonly_connection,
    record_import_finish,
    record_import_start,
    validate_metrics,
)
from metric_registry import INT_METRIC_KEYS

BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = default_data_dir(BASE_DIR)

# Matches server.py's HEALTH_DB_PATH convention, so both halves of the
# project agree on where the database lives without extra configuration.
DEFAULT_DB_PATH = Path(os.environ.get("HEALTH_DB_PATH", DATA_DIR / "health.db")).expanduser()

# "date" is the only column a CSV header must contain. Everything else is
# read only if present in that particular header (see _read_csv) — this
# list is the original set of columns from the project's first release,
# kept separate from METRIC_COLUMNS_ADDED_LATER only for that historical
# reason, not because either group is more "required" than the other.
CORE_METRIC_COLUMNS = ["steps", "sleep_hours", "resting_heart_rate"]

# Columns added after the original release. Kept separate from
# CORE_METRIC_COLUMNS only to document that history; treated identically.
OPTIONAL_COLUMNS = ["weight_kg", "workout_minutes", "mood", "water_ml", "heart_rate", "hrv_ms"]

DATE_FORMATS = ["%Y-%m-%d", "%m/%d/%Y"]

# Alternate header spellings accepted for each metric column, checked
# (case-insensitively, like the canonical name itself) after the exact
# column name and before giving up on that column — an explicit --map
# still overrides both. This is what lets a CSV exported from some other
# tool with e.g. a "step_count" or "bpm" column import without the user
# renaming anything or knowing this project's internal column names.
# Add to a list here to recognize another spelling; nothing else needs
# to change.
COLUMN_ALIASES: dict[str, list[str]] = {
    "steps": ["step_count", "daily_steps"],
    "sleep_hours": ["sleep", "sleep_duration"],
    "resting_heart_rate": ["resting_hr", "rhr"],
    "heart_rate": ["hr", "bpm"],
    "hrv_ms": ["hrv"],
    "weight_kg": ["weight", "body_weight"],
    "workout_minutes": ["exercise_minutes", "workout_mins"],
    "water_ml": ["water", "water_intake_ml"],
    "mood": ["mood_score"],
}


def _normalize_date(raw: str) -> str:
    raw = raw.strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    raise RowError(f"unrecognized date {raw!r} (use YYYY-MM-DD or MM/DD/YYYY)")


def _clean_number(raw: str) -> str:
    return raw.strip().replace("$", "").replace(",", "")


def _to_int(raw: str) -> int | None:
    raw = _clean_number(raw)
    if not raw:
        return None
    value = _to_float(raw)
    return None if value is None else int(value)


def _to_float(raw: str) -> float | None:
    raw = _clean_number(raw)
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise RowError(f"expected a number, got {raw!r}") from exc
    if not math.isfinite(value):
        # NaN/inf would otherwise crash int() or slip into a sum/mean.
        raise RowError(f"expected a finite number, got {raw!r}")
    return value


def _read_csv(csv_path: Path, column_map: dict[str, str] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """Read csv_path, matching column names case-insensitively.

    column_map (canonical column -> this CSV's actual header text, e.g.
    {"date": "Date", "steps": "Daily Steps"}) overrides the
    case-insensitive name match for whichever canonical columns it
    covers, so a CSV that doesn't use this project's exact header names
    can still be imported without renaming columns first — see --map
    in main() below. Columns not mentioned in column_map still fall back
    to the case-insensitive match.

    Returns (rows, present_columns) — the latter is whichever metric
    columns (core or added-later) actually appeared in this CSV's header,
    so the caller knows which ones to parse, validate, and upsert versus
    leave untouched. "date" is the only column required to be in the
    header at all; a CSV with just date + one metric column is valid.

    A metric column can also be matched by one of COLUMN_ALIASES's
    alternate spellings for it (e.g. "step_count" for "steps") when the
    exact canonical name isn't in the header — checked in the same
    case-insensitive way as the canonical name, and still overridden by
    an explicit column_map entry for that column.
    """
    column_map = column_map or {}
    with csv_path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            sys.exit(f"Error: {csv_path} appears to be empty.")
        fieldnames = reader.fieldnames
        header_map = {name.strip().lower(): name for name in fieldnames}

        def resolve(canonical: str) -> str | None:
            mapped = column_map.get(canonical)
            if mapped is not None:
                if mapped not in fieldnames:
                    sys.exit(
                        f"Error: --map {canonical}={mapped!r} but {csv_path} has no such "
                        f"column. Found columns: {', '.join(fieldnames)}"
                    )
                return mapped
            direct = header_map.get(canonical)
            if direct is not None:
                return direct
            for alias in COLUMN_ALIASES.get(canonical, []):
                found = header_map.get(alias)
                if found is not None:
                    return found
            return None

        date_col = resolve("date")
        if date_col is None:
            sys.exit(
                f"Error: {csv_path} is missing required column: date (use --map "
                f"date=<your column name> if it's named differently). "
                f"Found columns: {', '.join(reader.fieldnames)}"
            )
        present_columns = [c for c in ALL_METRIC_COLUMNS if resolve(c) is not None]
        wanted = {"date": date_col, **{c: resolve(c) for c in present_columns}}
        rows = []
        for raw_row in reader:
            rows.append({canonical: raw_row.get(original) for canonical, original in wanted.items()})
    return rows, present_columns


ALL_METRIC_COLUMNS = CORE_METRIC_COLUMNS + OPTIONAL_COLUMNS

# Parser for each metric column's raw CSV string.
_METRIC_PARSERS = {
    "steps": _to_int,
    "sleep_hours": _to_float,
    "resting_heart_rate": _to_int,
    "weight_kg": _to_float,
    "workout_minutes": _to_int,
    "mood": _to_int,
    "water_ml": _to_int,
    "heart_rate": _to_int,
    "hrv_ms": _to_float,
}


def _load_csv_rows(csv_path: Path, column_map: dict[str, str] | None = None) -> tuple[list[dict], list[str], int]:
    """Read this project's own CSV format and validate every non-empty observation
    through the canonical ingestion contract (ingest.normalize_batch). Returns
    (parsed_rows, present_columns, skipped) to match the shape init_health_db needs.
    """
    raw_rows, present_columns = _read_csv(csv_path, column_map)

    candidate_rows: list[tuple[int, str, dict[str, Any]]] = []  # (line_no, day, parsed_dict)
    pending_raws: list[dict[str, Any]] = []
    pending_slots: list[int] = []
    skipped = 0

    for i, row in enumerate(raw_rows, start=2):  # +2: header is line 1
        try:
            date_val = (row.get("date") or "").strip()
            if not date_val:
                raise RowError("missing date")
            day = _normalize_date(date_val)
            parsed: dict[str, Any] = {"date": day}
            row_obs: list[dict[str, Any]] = []
            for col in present_columns:
                val = _METRIC_PARSERS[col](row.get(col) or "")
                parsed[col] = val
                if val is not None:
                    row_obs.append(
                        {
                            "metric": col,
                            "timestamp": f"{day}T12:00:00",
                            "value": val,
                            "source": None,
                        }
                    )
            slot = len(candidate_rows)
            candidate_rows.append((i, day, parsed))
            for obs in row_obs:
                pending_raws.append(obs)
                pending_slots.append(slot)
        except RowError as exc:
            print(f"Skipping {csv_path} line {i}: {exc}", file=sys.stderr)
            skipped += 1

    bad_slots: set[int] = set()
    accepted_by_slot: dict[int, dict[str, Any]] = {
        slot: {"date": day} for slot, (_, day, _) in enumerate(candidate_rows)
    }
    for slot, (_, _, parsed) in enumerate(candidate_rows):
        for col in present_columns:
            if parsed[col] is None:
                accepted_by_slot[slot][col] = None

    if pending_raws:
        batch = normalize_batch(pending_raws)
        rejected_pos = dict(batch.rejected)
        for pos, reason in batch.rejected:
            slot = pending_slots[pos]
            if slot not in bad_slots:
                bad_slots.add(slot)
                line_no = candidate_rows[slot][0]
                print(f"Skipping {csv_path} line {line_no}: {reason}", file=sys.stderr)
                skipped += 1
        rec_iter = iter(batch.records)
        for pos in range(len(pending_raws)):
            if pos in rejected_pos:
                continue
            canonical = next(rec_iter)
            slot = pending_slots[pos]
            if slot in bad_slots:
                continue
            val_out: int | float = (
                int(round(canonical.value)) if canonical.metric in INT_METRIC_KEYS else float(canonical.value)
            )
            accepted_by_slot[slot][canonical.metric] = val_out

    parsed_rows = [accepted_by_slot[slot] for slot in range(len(candidate_rows)) if slot not in bad_slots]
    return parsed_rows, present_columns, skipped


# Human-readable label per metric column, used only by the --report table
# (e.g. "Steps" rather than the raw "steps" column name).
_METRIC_LABELS = {
    "steps": "Steps",
    "sleep_hours": "Sleep",
    "resting_heart_rate": "Resting HR",
    "heart_rate": "Heart Rate",
    "hrv_ms": "HRV",
    "weight_kg": "Weight",
    "workout_minutes": "Workout Minutes",
    "mood": "Mood",
    "water_ml": "Water",
}


def _print_import_report(
    source_path: Path,
    adapter_name: str,
    parsed_rows: list[dict],
    present_columns: list[str],
    skipped: int,
    unsupported_types: dict[str, int],
) -> None:
    """Print the human-facing "what actually happened" summary for
    --report: what was found in source_path, what made it into the
    database, what was skipped, and what this importer doesn't
    understand at all. Complements (doesn't replace) the one-line
    machine-parseable summary init_health_db always prints.
    """
    dates = [r["date"] for r in parsed_rows if r.get("date")]
    print()
    print("IMPORT COMPLETE")
    print()
    print(f"Source: {adapter_name} ({source_path.name})")
    if dates:
        print(f"Date range: {min(dates)} -> {max(dates)}")
    print()
    print("Imported:")
    if present_columns:
        for col in present_columns:
            days = sum(1 for r in parsed_rows if r.get(col) is not None)
            label = _METRIC_LABELS.get(col, col)
            print(f"  {label:<16} {days} day(s)")
    else:
        print("  (nothing — no recognized columns had data)")
    print()
    print(f"Skipped: {skipped} record(s)")
    if unsupported_types:
        total_unsupported = sum(unsupported_types.values())
        print(f"Unsupported: {len(unsupported_types)} record type(s), {total_unsupported} record(s) total")
        for rtype, count in sorted(unsupported_types.items(), key=lambda kv: -kv[1])[:10]:
            print(f"  {rtype}: {count}")
        if len(unsupported_types) > 10:
            print(f"  ...and {len(unsupported_types) - 10} more type(s)")
    else:
        print("Unsupported: 0 record types")
    print()


# Errors whose message only describes a position in the file (line, column, byte offset), so it is safe to keep as
# the recorded reason. Any other exception is recorded by class name alone: its message can quote a raw record
# value or the file's full path, and `imports.error` is read back by get_import_status.
_POSITIONAL_ERRORS = (ET.ParseError, json.JSONDecodeError, UnicodeDecodeError, csv.Error)


def _failure_reason(exc: BaseException, source_path: Path) -> str:
    if isinstance(exc, SystemExit):  # an adapter's own message, which quotes the file's full path
        return "the importer rejected the source file; its message was printed where the import was run"
    name = type(exc).__name__
    if isinstance(exc, _POSITIONAL_ERRORS):
        return f"{name}: {exc}".replace(str(source_path), Path(source_path).name)
    if isinstance(exc, OSError):
        return f"{name}: {exc.strerror or 'I/O error'}"
    return f"{name} while reading the source file; re-run the importer in a terminal for the details"


def _load_failure_reason(exc: BaseException) -> str:
    """The reason recorded for a run that failed while writing to the database. Like _failure_reason, only the
    exception class is kept: `imports.error` is read back by get_import_status, and a load-stage message can quote
    a metric name or value from the file, a database path, or other text that should not reach a model."""
    if isinstance(exc, KeyboardInterrupt):
        return "the import was interrupted"
    return f"{type(exc).__name__} while writing to the database; re-run the importer in a terminal for the details"


def _read_source_or_record_failure(db_path: Path, adapter_name: str, source_path: Path, read, *args):
    """Call read(*args), the step that parses the source file. If it raises, record the run as failed in `imports`
    before re-raising, so get_data_status reports IMPORT_FAILED instead of CURRENT. Before this, only a failure
    after parsing was recorded, so a truncated or unreadable export left no trace for the diagnostic tools. The
    exception (or SystemExit) still propagates unchanged; failing to record it only prints a warning, as for the
    load step."""
    try:
        return read(*args)
    except (Exception, SystemExit) as exc:
        try:
            conn = connect_writable(db_path)
            try:
                ensure_schema(conn)
                import_id = record_import_start(conn, adapter_name, source_path, coverage_before=dataset_coverage(conn))
                record_import_finish(conn, import_id, "failed", error=_failure_reason(exc, source_path))
            finally:
                conn.close()
        except Exception:
            print("Warning: could not record the failed import in the imports table.", file=sys.stderr)
        raise


def init_health_db(
    source_path: Path,
    db_path: Path,
    replace: bool,
    source: str = "auto",
    column_map: dict[str, str] | None = None,
    report: bool = False,
) -> None:
    """Import source_path into db_path.

    source picks which import_adapters.ADAPTERS entry reads source_path;
    "auto" (the default) guesses from the file extension via
    import_adapters.detect_adapter, "csv" is always this project's own
    format (handled directly here — see _load_csv_rows), and any other
    name must be a key in import_adapters.ADAPTERS. column_map only
    applies to the csv path (see --map in main()) and is ignored
    otherwise. report prints the fuller "what was found / imported /
    skipped / unsupported" breakdown (see --report), in addition to the
    one-line summary this always prints.
    """
    adapter_name = detect_adapter(source_path) if source == "auto" else source
    raw_measurements: list[dict] = []
    unsupported_types: dict[str, int] = {}

    if adapter_name == "csv":
        parsed_rows, present_columns, skipped = _read_source_or_record_failure(
            db_path, adapter_name, source_path, _load_csv_rows, source_path, column_map
        )
    else:
        if adapter_name not in ADAPTERS:
            sys.exit(f"Error: unknown import source {adapter_name!r}. Available: csv, {', '.join(ADAPTERS)}")
        adapted = _read_source_or_record_failure(
            db_path, adapter_name, source_path, ADAPTERS[adapter_name], source_path
        )
        parsed_rows, skipped, raw_measurements = _validate_adapted(adapted, source_path)
        present_columns = adapted.present_columns
        unsupported_types = adapted.unsupported_types

    conn = connect_writable(db_path)
    try:
        ensure_schema(conn)
        stats = _load_rows(conn, adapter_name, source_path, parsed_rows, skipped, raw_measurements, replace)
    finally:
        conn.close()

    if report:
        _print_import_report(source_path, adapter_name, parsed_rows, present_columns, skipped, unsupported_types)

    if present_columns:
        print(f"Loaded columns: {', '.join(present_columns)}")
    if raw_measurements:
        print(f"Loaded {len(raw_measurements)} raw measurement(s) with source provenance.")
    print(
        f"Health DB ready at {db_path}: {len(parsed_rows)} row(s) loaded, {skipped} skipped. (source: {adapter_name})"
    )
    print(
        f"Import: {stats['added']} added, {stats['updated']} updated, "
        f"{stats['unchanged']} unchanged, {stats['removed']} removed."
    )


def _validate_adapted(adapted: AdaptedImport, source_path: Path) -> tuple[list[dict], int, list[dict]]:
    """Check an adapter's day rows against the metric bounds. Returns (parsed_rows, skipped, raw_measurements):
    the rows that passed, the adapter's own skip count plus the rows that failed, and the raw observations of
    the days that passed."""
    parsed_rows: list[dict] = []
    skipped = adapted.skipped
    skipped_days: set[str] = set()
    for row in adapted.rows:
        try:
            validate_metrics({k: v for k, v in row.items() if k != "date"})
            parsed_rows.append(row)
        except ValueError as exc:
            print(f"Skipping {source_path} date {row.get('date')}: {exc}", file=sys.stderr)
            skipped += 1
            skipped_days.add(row["date"])
    # daily_metrics is projected from the raw observations, not from the
    # day rows, so "skipping" a day must also drop its raw rows -- otherwise
    # a day reported as skipped (e.g. a daily total out of bounds) is
    # imported anyway.
    raw_measurements = [m for m in adapted.raw_measurements if m["timestamp"][:10] not in skipped_days]
    return parsed_rows, skipped, raw_measurements


def _load_rows(
    conn,
    adapter_name: str,
    source_path: Path,
    parsed_rows: list[dict],
    skipped: int,
    raw_measurements: list[dict],
    replace: bool,
) -> dict[str, Any]:
    """Write one parsed import to `conn` (already at the current schema) and record the run in `imports`, as
    'succeeded' or, if the write raises, as 'failed' before re-raising. Returns import_measurements' stats."""
    raw_metric_names = frozenset(m["metric"] for m in raw_measurements)
    daily_rows = measurement_rows_from_daily(parsed_rows, skip_metrics=raw_metric_names)
    # source_type wasn't part of AdaptedImport.raw_measurements' own
    # shape (see import_adapters.py) -- every provenance-aware source
    # so far is a wearable, so this stamps that in, same as the old
    # per-row insert_measurement call used to.
    raw_measurements = [{**m, "source_type": m.get("source_type", "wearable")} for m in raw_measurements]
    # Merged into a single import_measurements call (rather than
    # one for daily_rows and one for raw_measurements) so --replace's
    # "wipe every row this importer has ever written first" only
    # happens once, against the full set -- two separate calls would
    # have the second wipe out what the first had just inserted. See
    # logic.measurement_rows_from_daily's skip_metrics param for why
    # daily_rows never duplicates a metric raw_measurements already
    # covers.
    import_id = record_import_start(conn, adapter_name, source_path, coverage_before=dataset_coverage(conn))
    try:
        stats = import_measurements(conn, adapter_name, daily_rows + raw_measurements, replace=replace)
    except BaseException as exc:
        try:
            record_import_finish(conn, import_id, "failed", error=_load_failure_reason(exc))
        except Exception:
            print("Warning: could not record the failed import in the imports table.", file=sys.stderr)
        raise
    record_import_finish(
        conn,
        import_id,
        "succeeded",
        rows_loaded=len(parsed_rows),
        rows_skipped=skipped,
        measurements_written=stats["added"] + stats["updated"],
        records_seen=stats["seen"],
        records_added=stats["added"],
        records_updated=stats["updated"],
        records_unchanged=stats["unchanged"],
        records_removed=stats["removed"],
        coverage_after=dataset_coverage(conn),
    )
    return stats


class ImportOutcome(NamedTuple):
    stats: dict[str, Any]  # import_measurements' {"seen", "added", "updated", "unchanged", "removed", "verify"}
    rows_loaded: int  # day rows that passed validation
    skipped: int  # records or day rows the adapter or the bounds check skipped
    present_columns: list[str]


def import_adapted(
    conn, adapter_name: str, source_path: Path, adapted: AdaptedImport, replace: bool = False
) -> ImportOutcome:
    """Load an adapter's output into an open writable connection through the same steps the
    quantified-self-init-db CLI uses: the bounds check, import_measurements under `adapter_name` as the
    importer, and a row in `imports`. For callers that parse a source themselves, such as the live sync
    connectors (connectors/), so their data takes exactly the path a file import takes. source_path is only
    recorded (its name and SHA-256) and used in messages."""
    ensure_schema(conn)
    parsed_rows, skipped, raw_measurements = _validate_adapted(adapted, source_path)
    stats = _load_rows(conn, adapter_name, source_path, parsed_rows, skipped, raw_measurements, replace)
    return ImportOutcome(stats, len(parsed_rows), skipped, list(adapted.present_columns))


def _refuse_demo_over_real_data(db_path: Path) -> None:
    """Exit, having written nothing, unless db_path is absent, empty of records or holds only demo data."""
    if not db_path.exists() or db_path.stat().st_size == 0:
        return
    try:
        with readonly_connection(db_path) as conn:
            safe = not has_recorded_data(conn) or is_demo_only(conn)
    except Exception:  # not SQLite, wrong passphrase, unreadable: all reasons not to write
        safe = False
    if not safe:
        sys.exit(
            f"Error: {db_path} already exists and may hold real data, so --demo did not touch it.\n"
            "Next step: put the demo in its own file, for example:\n"
            "  quantified-self-init-db --demo --db-path ~/quantified-self-demo.db"
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Load a health-data export into the Quantified Self health SQLite database."
    )
    parser.add_argument(
        "source_path",
        type=Path,
        nargs="?",
        default=None,
        help="Path to the source export file (CSV, XML, or ZIP). Required unless --demo is passed.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Seed the database with 60 days of synthetic health data for instant testing.",
    )
    parser.add_argument(
        "--source",
        choices=["auto", "csv", *ADAPTERS],
        default="auto",
        help=(
            "Which import format source_path is. 'auto' (default) guesses "
            "from the file extension (.xml or an Apple Health export.zip -> "
            "apple-health, anything else -> csv). See import_adapters.py for "
            "what each non-csv adapter supports."
        ),
    )
    parser.add_argument(
        "--map",
        action="append",
        metavar="COLUMN=HEADER",
        dest="column_map",
        help=(
            "Map a canonical column to a differently-named header in your CSV, so you "
            "don't have to rename columns yourself. Repeatable, csv source only. Example: "
            '--map date=Date --map steps="Daily Steps" --map sleep_hours="Sleep Duration". '
            f"COLUMN must be one of: date, {', '.join(ALL_METRIC_COLUMNS)}."
        ),
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Clear existing rows in the table first, instead of appending/upserting.",
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help=(
            "Print a fuller import report — source, date range, imported day counts per "
            "metric, records skipped, and record types this importer doesn't map at all — "
            "in addition to the usual one-line summary."
        ),
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=(
            "Where to create/update the SQLite database. Defaults to the "
            "HEALTH_DB_PATH environment variable if set (same variable "
            "server.py reads), otherwise data/health.db next to this script "
            f"(currently: {DEFAULT_DB_PATH})."
        ),
    )
    args = parser.parse_args()

    db_path = args.db_path.expanduser()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    if args.demo:
        if args.source_path:
            sys.exit("Error: cannot specify both source_path and --demo")
        import tempfile
        from datetime import date, timedelta

        from sample_data.generate_sample_data import generate_rows, write_csv

        _refuse_demo_over_real_data(db_path)
        # 60 days ending yesterday so get_data_status reports CURRENT
        start_date = date.today() - timedelta(days=60)
        rows = generate_rows(seed=42, days=60, start_date=start_date)
        with tempfile.TemporaryDirectory() as tmp_dir:
            demo_csv = Path(tmp_dir) / DEMO_SOURCE_FILE
            write_csv(rows, demo_csv)
            # Always replace: the guard above proved there is nothing but demo data to replace, and a
            # later re-run then re-dates the same 60 days instead of accumulating old ones.
            init_health_db(demo_csv, db_path, True, "csv", {}, args.report)
        print("\n✨ Demo database initialized with 60 days of SYNTHETIC data (not real health data).")
        print(f"Database ready at: {db_path}")
        print("Next: run quantified-self-doctor with the same --db-path, then connect your MCP client and ask:")
        print('  • "How has my sleep duration changed over the last 30 days?"')
        return

    if not args.source_path:
        sys.exit("Error: source_path is required (or pass --demo to seed sample data)")

    if not args.source_path.exists():
        sys.exit(f"Error: source file not found at {args.source_path}")

    column_map: dict[str, str] = {}
    for item in args.column_map or []:
        canonical, sep, header = item.partition("=")
        canonical, header = canonical.strip().lower(), header.strip()
        if not sep:
            sys.exit(f"Error: --map expects COLUMN=HEADER, got {item!r}")
        if canonical != "date" and canonical not in ALL_METRIC_COLUMNS:
            sys.exit(
                f"Error: --map column {canonical!r} is not recognized. Valid: date, {', '.join(ALL_METRIC_COLUMNS)}"
            )
        if not header:
            sys.exit(f"Error: --map {item!r} has an empty header")
        column_map[canonical] = header

    db_path = args.db_path.expanduser()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    init_health_db(args.source_path, db_path, args.replace, args.source, column_map, args.report)


if __name__ == "__main__":
    main()
