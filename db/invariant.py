"""Runtime entrypoints over the schema/trigger DDL in db/schema.sql and
db/aggregation.py. Keep this module thin: all aggregation semantics live in
aggregation.py so there is exactly one place to change them."""

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import aggregation

_SCHEMA_PATH = Path(__file__).parent / "schema.sql"


class ProjectionRecoveryError(sqlite3.DatabaseError):
    """daily_metrics disagrees with measurements and could not be rebuilt. The message carries no data."""


# Columns the projection SQL and triggers read that a table created by an older release lacks. Added here,
# guarded, rather than only in a numbered migration, because migrations 7, 8 and 10 rebuild the projection
# with the current SQL before migration 11 runs.
_ADDED_MEASUREMENT_COLUMNS = {"hrv_algorithm": "TEXT", "source_field": "TEXT", "device_model": "TEXT"}
_DAILY_METRICS_STATISTIC_COLUMNS = {"hrv_algorithm": "TEXT"}


def _ensure_added_columns(conn: sqlite3.Connection) -> None:
    measurement_columns = {row[1] for row in conn.execute("PRAGMA table_info(measurements)")}
    for name, declaration in _ADDED_MEASUREMENT_COLUMNS.items():
        if name not in measurement_columns:
            conn.execute(f"ALTER TABLE measurements ADD COLUMN {name} {declaration}")
    daily_columns = {row[1] for row in conn.execute("PRAGMA table_info(daily_metrics)")}
    # Only the narrow projection (it has a metric column); a pre-v7 wide table is left as it is.
    if "metric" in daily_columns:
        for name, declaration in _DAILY_METRICS_STATISTIC_COLUMNS.items():
            if name not in daily_columns:
                conn.execute(f"ALTER TABLE daily_metrics ADD COLUMN {name} {declaration}")
    conn.commit()


def bootstrap(conn: sqlite3.Connection) -> None:
    """Create tables (if needed), add the columns an older table lacks, and (re)install the
    write-path triggers. Safe to call on every app startup — DROP TRIGGER IF EXISTS makes trigger
    installation idempotent. This is the *only* place table/trigger DDL for
    measurements/daily_metrics/aggregation_rules should be issued from, so
    logic.py's ensure_schema calls into this rather than duplicating it."""
    conn.executescript(_SCHEMA_PATH.read_text())
    _ensure_added_columns(conn)
    install_triggers(conn)


def install_triggers(conn: sqlite3.Connection) -> None:
    """(Re)install just the write-path triggers, without touching table DDL.
    Used after a bulk import temporarily drops them (see bulk_insert_measurements).

    The drop-and-create runs in one transaction, so another connection never sees the triggers missing (and
    a concurrent install cannot fail with "trigger already exists")."""
    try:
        conn.executescript(f"BEGIN IMMEDIATE;\n{aggregation.generate_trigger_sql()}\nCOMMIT;")
    except BaseException:
        conn.rollback()
        raise


def drop_triggers(conn: sqlite3.Connection) -> None:
    """Drop the three measurements triggers. SQLite has no DISABLE TRIGGER,
    so a large bulk load drops them outright, loads data with plain INSERTs
    (validated against aggregation_rules up front, in Python, since RAISE(ABORT)
    isn't there to catch an unsupported metric while they're down), and calls
    install_triggers() again afterward — see bulk_insert_measurements."""
    conn.executescript(
        """
        DROP TRIGGER IF EXISTS trg_measurements_ai;
        DROP TRIGGER IF EXISTS trg_measurements_au;
        DROP TRIGGER IF EXISTS trg_measurements_ad;
        """
    )
    conn.commit()


def verify(conn: sqlite3.Connection) -> dict:
    """Read-only. Returns one of:
      {"status": "ok", "issues": []}
      {"status": "unsupported_metric", "issues": [...]}
      {"status": "mismatch", "issues": [...]}
    Never mutates.

    "unsupported_metric" takes priority over "mismatch": if raw measurements
    exist for a metric with no aggregation_rules entry, there is no canonical
    value to diff against, so that's reported distinctly rather than folded
    into a generic mismatch (task P0 #13). Normal writes can never actually
    produce this case (the INSERT/UPDATE triggers RAISE(ABORT, ...) first),
    but verify() also has to catch a database that reached this state some
    other way (e.g. a restored backup, or a rule deleted after the fact —
    see #8), since it is the audit of last resort.
    """
    rows = conn.execute(aggregation.generate_verify_sql()).fetchall()
    issues = [{"date": r[0], "metric": r[1], "issue": r[2], "expected": r[3], "stored": r[4]} for r in rows]
    if not issues:
        return {"status": "ok", "issues": []}
    if any(i["issue"] == "unsupported_metric" for i in issues):
        return {"status": "unsupported_metric", "issues": issues}
    return {"status": "mismatch", "issues": issues}


def repair(conn: sqlite3.Connection) -> dict:
    """Rebuild daily_metrics from raw measurements for every metric with a
    rule. Intended for bulk import / post-corruption recovery, not for
    normal writes (those are handled by triggers). Runs in one transaction:
    if the rebuild fails part-way, the previous projection is restored rather
    than left half-deleted. Deterministic and idempotent: repeating it with
    unchanged measurements yields identical rows (aggregated_at aside).
    Returns verify() after rebuilding so callers can confirm the invariant
    now holds."""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        _rebuild(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return verify(conn)


def _rebuild(conn: sqlite3.Connection) -> None:
    """Replace the projection inside the caller's transaction."""
    delete_sql, insert_sql = aggregation.generate_repair_statements()
    conn.execute(delete_sql)
    conn.execute(insert_sql)


def needs_recovery(conn: sqlite3.Connection) -> bool:
    """Read-only. True if a row of daily_metrics is missing, stale or orphaned for a metric that has an
    aggregation rule. Metrics without a rule are ignored: a rebuild leaves their rows alone, so counting them
    would rebuild on every start and never succeed."""
    known = {row[0] for row in conn.execute("SELECT metric FROM aggregation_rules")}
    return any(issue["metric"] in known and issue["issue"] != "unsupported_metric" for issue in verify(conn)["issues"])


def recover(conn: sqlite3.Connection) -> bool:
    """Rebuild daily_metrics only if needs_recovery(), as one transaction that holds SQLite's write lock from
    the check to the commit. The result is verified before it is committed, so other connections see either
    the old projection or a consistent new one. Returns True if it rebuilt. On any failure nothing changes and
    ProjectionRecoveryError is raised."""
    try:
        conn.execute("BEGIN IMMEDIATE")
        stale = needs_recovery(conn)
        if stale:
            _rebuild(conn)
            if needs_recovery(conn):
                raise ProjectionRecoveryError("still inconsistent after the rebuild")
        conn.commit()
    except Exception as exc:
        conn.rollback()
        # Only the exception class: a driver message is not guaranteed to be free of paths or values.
        raise ProjectionRecoveryError(
            "daily_metrics does not match measurements and could not be rebuilt "
            f"({type(exc).__name__}). Nothing was changed. Close other programs using the database, check "
            "free disk space and file permissions, then start again."
        ) from None
    except BaseException:
        conn.rollback()
        raise
    return stale


def normalize_hrv_algorithm(metric: str, algorithm: Any) -> str | None:
    """The hrv_algorithm to store for a row: 'unknown' for an hrv_ms row that names none, the given one if it
    is one of aggregation.HRV_ALGORITHMS, None for every other metric. Raises ValueError for an unrecognised
    algorithm, or for one set on a metric other than hrv_ms -- never guesses."""
    if metric != aggregation.HRV_METRIC:
        if algorithm is not None:
            raise ValueError(f"hrv_algorithm applies to {aggregation.HRV_METRIC} only, not {metric!r}")
        return None
    if algorithm is None:
        return "unknown"
    if algorithm not in aggregation.HRV_ALGORITHMS:
        raise ValueError(f"hrv_algorithm must be one of {', '.join(aggregation.HRV_ALGORITHMS)}, got {algorithm!r}")
    return str(algorithm)


def assert_metrics_supported(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> None:
    """Raise ValueError, touching nothing, if any row's metric has no
    aggregation_rules entry."""
    known = {r[0] for r in conn.execute("SELECT metric FROM aggregation_rules")}
    unsupported = sorted({row["metric"] for row in rows if row["metric"] not in known})
    if unsupported:
        raise ValueError(f"no aggregation_rules entry for metric(s): {', '.join(unsupported)}")


def bulk_insert_measurements(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    before_insert: Callable[[sqlite3.Connection], None] | None = None,
) -> dict:
    """Efficient path for large imports (task P0 #15): temporarily drop the
    write-path triggers, insert every row with one executemany, reinstall
    the triggers, then run a single repair() rather than recomputing the
    daily projection once per inserted row.

    Each row must have metric/value/timestamp; unit/source/source_type/
    importer/imported_at/hrv_algorithm/source_field/device_model are optional (None if
    omitted; an hrv_ms row with no hrv_algorithm is stored as 'unknown', see
    normalize_hrv_algorithm, which also rejects an invalid one up front, since
    the trigger guard is down during the load). Every metric is
    checked against aggregation_rules *before* anything is changed — with
    the triggers down there is no RAISE(ABORT) to catch this mid-batch, so
    the check happens up front in Python instead, and the whole batch is
    rejected together (matching #7: an unsupported metric must never create
    an orphaned raw measurement, bulk path included).

    `before_insert`, if given, runs on the connection inside the same
    transaction as the insert (e.g. the deletes an idempotent re-import needs),
    so a failure anywhere rolls back both and the previous measurements and
    projection stay exactly as they were. Returns the verify() result after
    rebuilding, so a caller gets the same read-only confirmation repair() gives.
    """
    if not rows and before_insert is None:
        # Nothing to write. But an earlier run may have committed its rows and then failed before the
        # rebuild below (the commit and the rebuild are separate transactions), and a retry of it finds
        # every row already stored, so it ends up here. Rebuild then, or the retry reports success while
        # the projection stays behind the measurements.
        result = verify(conn)
        return repair(conn) if result["status"] == "mismatch" else result

    assert_metrics_supported(conn, rows)
    algorithms = [normalize_hrv_algorithm(row["metric"], row.get("hrv_algorithm")) for row in rows]

    drop_triggers(conn)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if before_insert is not None:
                before_insert(conn)
            conn.executemany(
                "INSERT INTO measurements (timestamp, metric, value, unit, source, source_type, importer, imported_at, "
                "hrv_algorithm, source_field, device_model) "
                "VALUES (:timestamp, :metric, :value, :unit, :source, :source_type, :importer, :imported_at, "
                ":hrv_algorithm, :source_field, :device_model)",
                [
                    {
                        "timestamp": row["timestamp"],
                        "metric": row["metric"],
                        "value": row["value"],
                        "unit": row.get("unit"),
                        "source": row.get("source"),
                        "source_type": row.get("source_type"),
                        "importer": row.get("importer"),
                        "imported_at": row.get("imported_at"),
                        "hrv_algorithm": algorithm,
                        "source_field": row.get("source_field"),
                        "device_model": row.get("device_model"),
                    }
                    for row, algorithm in zip(rows, algorithms, strict=True)
                ],
            )
            conn.commit()
        except BaseException:
            # BaseException, not Exception: Ctrl-C (KeyboardInterrupt) and SystemExit must roll back too. The
            # finally block below runs executescript, which COMMITS any open transaction first, so without this
            # an interrupt would make the purge and a partial insert permanent.
            conn.rollback()
            raise
    finally:
        install_triggers(conn)
    return repair(conn)


def get_source_priority(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Every configured priority list, best source first: {"*": [...], metric: [...]}.
    A metric with its own list uses only that list; every other metric uses the
    "*" list. Empty when nothing is configured."""
    lists: dict[str, list[str]] = {}
    for metric, source in conn.execute("SELECT metric, source FROM source_priority ORDER BY metric, rank"):
        lists.setdefault(metric, []).append(source)
    return lists


def set_source_priority(conn: sqlite3.Connection, metric: str, sources: list[str]) -> dict:
    """Replace the priority list for `metric` ("*" = the default for every metric
    without its own list) with `sources`, best first; an empty list removes it.
    Re-projects the affected daily_metrics rows in the same transaction, so the
    projection never reflects a stale priority, and returns verify() afterwards.
    Raises ValueError, changing nothing, for an unknown metric or an empty or
    duplicated source name."""
    known = {r[0] for r in conn.execute("SELECT metric FROM aggregation_rules")}
    if metric != aggregation.GLOBAL_PRIORITY_SCOPE and metric not in known:
        raise ValueError(
            f"unknown metric {metric!r}: use '{aggregation.GLOBAL_PRIORITY_SCOPE}' or one of {', '.join(sorted(known))}"
        )
    if any(not isinstance(s, str) or not s for s in sources):
        raise ValueError("source names must be non-empty strings")
    if len(set(sources)) != len(sources):
        raise ValueError("duplicate source name in priority list")

    targets = sorted(known) if metric == aggregation.GLOBAL_PRIORITY_SCOPE else [metric]
    delete_sql, insert_sql = aggregation.generate_scoped_repair_statements()
    try:
        conn.execute("DELETE FROM source_priority WHERE metric = ?", (metric,))
        conn.executemany(
            "INSERT INTO source_priority (metric, rank, source) VALUES (?, ?, ?)",
            [(metric, rank, source) for rank, source in enumerate(sources, start=1)],
        )
        for target in targets:
            conn.execute(delete_sql, {"metric": target})
            conn.execute(insert_sql, {"metric": target})
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return verify(conn)
