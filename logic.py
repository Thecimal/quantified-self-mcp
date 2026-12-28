"""
logic.py
========
Framework-free helpers shared by server.py and init_db.py: date parsing,
date-range resolution, numeric aggregation, and the health database schema.

Deliberately dependency-free (standard library only) so it can be imported
and unit-tested without installing fastmcp — see tests/test_logic.py. The
one exception is optional, at-rest database encryption support: if
HEALTH_DB_PASSPHRASE is set, connect_writable/readonly_connection open the
database through the sqlcipher3 package instead of the standard library's
sqlite3, so the file itself is unreadable without that passphrase — see
"Database encryption" below, and README.md for setup and the (considerable)
alternative of just using OS-level full-disk encryption instead.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import sys
import tempfile
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

from db import invariant as db_invariant
from db.aggregation import HRV_ALGORITHMS, HRV_METRIC, KNOWN_HRV_ALGORITHMS
from ingest import MAX_TEXT_LENGTH
from metric_registry import METRICS, metric_bounds

logger = logging.getLogger("quantified-self-mcp")

HEALTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_metrics (
    date TEXT PRIMARY KEY,
    steps INTEGER,
    sleep_hours REAL,
    resting_heart_rate INTEGER
);
"""

# Columns added after the original release. Kept separate from HEALTH_SCHEMA
# (rather than just relying on CREATE TABLE) because CREATE TABLE IF NOT
# EXISTS does nothing for a daily_metrics table that already exists from an
# older version of this project — the v2 migration below adds these to any
# such table so upgrading never requires deleting your database.
ADDED_COLUMNS = {
    "weight_kg": "REAL",
    "workout_minutes": "INTEGER",
    "mood": "INTEGER",
    "water_ml": "INTEGER",
}

# Raw, source-level measurements — one row per observation rather than one
# row per day. daily_metrics stays the aggregate table analytics.py reads;
# measurements is the finer-grained layer underneath it: multiple
# measurements of the same metric on the same day (e.g. several workouts,
# or an Apple Watch reading heart rate every few minutes) can each be kept,
# with enough context (timestamp, source, source_type) to later explain a
# daily_metrics value rather than just state it. Nothing currently derives
# daily_metrics rows from this table automatically — see
# aggregate_measurements_to_daily for a helper that does that on request.
# Provenance columns added after measurements' original release (schema
# v3 -> v4) — *where* an observation came from, distinct from `source`
# (the device/app itself): `importer` is which import path wrote the row
# ("apple-health", "csv", or None for a manually logged measurement),
# `imported_at` is when that import ran, separate from `timestamp` (when
# the observation itself happened) and `created_at` (when this row was
# inserted, i.e. import time as well but not intended to be app-facing).
# Kept as a v4 ALTER TABLE (rather than folding into MEASUREMENTS_SCHEMA's
# CREATE TABLE) for the same reason ADDED_COLUMNS/v2 is separate from
# HEALTH_SCHEMA: CREATE TABLE IF NOT EXISTS is a no-op against a
# measurements table that already exists from schema v3.
MEASUREMENT_PROVENANCE_COLUMNS = {
    "importer": "TEXT",
    "imported_at": "TEXT",
}

MEASUREMENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS measurements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    metric TEXT NOT NULL,
    value REAL NOT NULL,
    unit TEXT,
    source TEXT,
    source_type TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_measurements_metric_timestamp ON measurements (metric, timestamp);
"""


def _migrate_v1_create_table(conn: sqlite3.Connection) -> None:
    conn.executescript(HEALTH_SCHEMA)


def _migrate_v2_add_weight_workout_mood_water(conn: sqlite3.Connection) -> None:
    # Guarded by an existence check (rather than a bare ALTER TABLE) so this
    # stays safe to run against a database that already has some or all of
    # these columns from before schema versioning existed — see
    # test_ensure_schema_heals_version_for_a_pre_versioning_database.
    existing = {row[1] for row in conn.execute("PRAGMA table_info(daily_metrics)")}
    for name, sqltype in ADDED_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE daily_metrics ADD COLUMN {name} {sqltype}")


# Ordered, versioned migrations, applied via SQLite's own PRAGMA user_version
# (an integer stored in the database file itself — no separate migrations
# table needed). Add new schema changes by appending a new (version,
# description, function) entry here; never edit or remove an existing one,
# even to fix a mistake, since a migration may have already run against a
# real database — write a new migration to correct it instead.
def _migrate_v3_create_measurements_table(conn: sqlite3.Connection) -> None:
    conn.executescript(MEASUREMENTS_SCHEMA)


def _migrate_v4_add_measurement_provenance_columns(conn: sqlite3.Connection) -> None:
    # Guarded existence check, same reasoning as v2 above: safe to re-run
    # against a measurements table that already has these columns.
    existing = {row[1] for row in conn.execute("PRAGMA table_info(measurements)")}
    for name, sqltype in MEASUREMENT_PROVENANCE_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE measurements ADD COLUMN {name} {sqltype}")


V5_ADDED_COLUMNS = {
    "heart_rate": "INTEGER",
    "hrv_ms": "REAL",
}


def _migrate_v5_add_heart_rate_hrv_columns(conn: sqlite3.Connection) -> None:
    # Same guarded-existence pattern as v2: safe against a daily_metrics
    # table that already has one or both columns.
    existing = {row[1] for row in conn.execute("PRAGMA table_info(daily_metrics)")}
    for name, sqltype in V5_ADDED_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE daily_metrics ADD COLUMN {name} {sqltype}")


# workout_sessions holds one row per discrete workout, with the structured
# detail a single workout_minutes number can't carry: what kind of activity
# it was, when it started, how intense it was, and the heart-rate response
# to it. This sits alongside daily_metrics/measurements rather than
# replacing either — workout_minutes on daily_metrics stays the fast daily
# total analytics.py reads, while a day's workout_sessions rows are what
# explain_metric_change and get_recent_changes pull in to say *why* that
# total looks the way it does.
WORKOUT_SESSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS workout_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    activity_type TEXT NOT NULL,
    start_time TEXT,
    duration_minutes INTEGER NOT NULL,
    intensity TEXT,
    avg_heart_rate INTEGER,
    max_heart_rate INTEGER,
    source TEXT,
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_workout_sessions_date ON workout_sessions (date);
"""

# Free-form activity_type is allowed (see insert_workout_session), but
# intensity is kept to a fixed, small vocabulary so callers building
# on top of it (analytics, explain_metric_change) can compare/group on it
# reliably instead of dealing with arbitrary strings.
WORKOUT_INTENSITIES = frozenset({"low", "moderate", "high"})


def _migrate_v6_create_workout_sessions_table(conn: sqlite3.Connection) -> None:
    conn.executescript(WORKOUT_SESSIONS_SCHEMA)


# Every column daily_metrics has ever gained (v1's original three plus
# ADDED_COLUMNS/V5_ADDED_COLUMNS) -- exactly the metric set db/schema.sql's
# aggregation_rules seeds, so a value in any of these columns is guaranteed
# to have a home in the new projection. Kept as its own tuple (rather than
# reused from METRIC_COLUMNS, which lives in server.py) since this module
# has no server.py dependency and migrations must stay self-contained.
_V6_DAILY_METRICS_COLUMNS = ("steps", "sleep_hours", "resting_heart_rate", *ADDED_COLUMNS, *V5_ADDED_COLUMNS)


def _migrate_v7_project_daily_metrics_from_measurements(conn: sqlite3.Connection) -> None:
    """Retires the old daily_metrics table -- one row per date, one column
    per metric, upserted into directly by the old upsert_metrics -- in
    favor of the narrow, trigger-maintained projection defined in
    db/schema.sql and db/invariant.py: one row per (date, metric), derived
    from measurements and never written to directly. See those modules for
    that design.

    Every value already sitting in the wide table has no measurements row
    backing it (it was written straight into daily_metrics by
    upsert_metrics/log_daily_metric/init_db's CSV import, never through
    insert_measurement), so before the old table is renamed out of the
    way, each non-null cell is turned into one synthetic measurements row
    (importer="legacy-daily-metrics-migration") -- this both preserves the
    value and gives the new projection something to derive it from. A
    synthetic row's timestamp is noon on its date, since the old table
    only ever tracked a day, not a time of day.

    By the time this runs, migrations 1/2/5 guarantee the wide table
    exists with its full historical column set (empty for a brand-new
    database, populated for one that predates this migration) -- so unlike
    v2/v4/v5's defensive existence checks (needed because *those* run
    against a database that might already have some of their columns from
    before schema versioning existed), this one can assume the wide shape
    unconditionally; PRAGMA user_version guarantees it only ever runs
    once, and only after 1/2/5 already have.

    Renames rather than drops the old table (to daily_metrics_legacy_v6)
    so nothing is destroyed if this needs auditing later. db_invariant
    .bootstrap() then creates the new narrow daily_metrics table fresh
    (the rename freed the name), and repair() populates it from
    measurements, migrated rows included.
    """
    existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(daily_metrics)")}
    if "metric" in existing_columns or not existing_columns:
        # An earlier run of this migration was interrupted after it had already moved the wide table aside
        # (user_version is only advanced after it returns). Its data is migrated and the wide table is gone, so
        # redo only the idempotent tail instead of failing on the wide-table SELECT below forever.
        db_invariant.bootstrap(conn)
        db_invariant.repair(conn)
        return
    columns = ", ".join(_V6_DAILY_METRICS_COLUMNS)
    rows = conn.execute(f"SELECT date, {columns} FROM daily_metrics").fetchall()
    imported_at = datetime.now().isoformat(timespec="seconds")
    synthetic = [
        {
            "timestamp": f"{row[0]}T12:00:00",
            "metric": metric,
            "value": value,
            "unit": None,
            "source": None,
            "source_type": None,
            "importer": "legacy-daily-metrics-migration",
            "imported_at": imported_at,
        }
        for row in rows
        for metric, value in zip(_V6_DAILY_METRICS_COLUMNS, row[1:], strict=True)
        if value is not None
    ]
    if synthetic:
        conn.executemany(
            "INSERT INTO measurements (timestamp, metric, value, unit, source, source_type, importer, imported_at) "
            "VALUES (:timestamp, :metric, :value, :unit, :source, :source_type, :importer, :imported_at)",
            synthetic,
        )
    conn.execute("ALTER TABLE daily_metrics RENAME TO daily_metrics_legacy_v6")
    conn.commit()
    db_invariant.bootstrap(conn)
    db_invariant.repair(conn)


# Columns daily_metrics gained when the projection started resolving one source
# per (metric, day) -- see db/aggregation.py. daily_metrics is derived data, so
# adding them and rebuilding loses nothing.
_V8_DAILY_METRICS_COLUMNS = {
    "resolved_source": "TEXT",
    "source_count": "INTEGER NOT NULL DEFAULT 1",
    "resolution": "TEXT NOT NULL DEFAULT 'single' CHECK (resolution IN ('single', 'priority', 'fallback'))",
}


def _migrate_v8_resolve_sources_in_projection(conn: sqlite3.Connection) -> None:
    """Give daily_metrics its source-resolution columns, create source_priority,
    seed the one default rank (manual daily-log entries first, once, so removing
    it later sticks), and rebuild the projection so days that used to blend or
    sum several sources are recomputed from a single one. Guarded like v2/v4/v5:
    a brand-new database reaches this with the columns already there, because
    v7 creates the table from the current db/schema.sql."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(daily_metrics)")}
    for name, declaration in _V8_DAILY_METRICS_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE daily_metrics ADD COLUMN {name} {declaration}")
    conn.commit()
    db_invariant.bootstrap(conn)
    conn.execute("INSERT OR IGNORE INTO source_priority (metric, rank, source) VALUES ('*', 1, ?)", (DAILY_LOG_SOURCE,))
    conn.commit()
    db_invariant.repair(conn)


_V9_IMPORT_COLUMNS = {
    "records_seen": "INTEGER",
    "records_added": "INTEGER",
    "records_updated": "INTEGER",
    "records_unchanged": "INTEGER",
    "records_removed": "INTEGER",
    "coverage_before_start": "TEXT",
    "coverage_before_end": "TEXT",
    "coverage_after_start": "TEXT",
    "coverage_after_end": "TEXT",
}


def _migrate_v9_add_import_audit_columns(conn: sqlite3.Connection) -> None:
    """Give `imports` its audit columns (what each run added, updated, left unchanged and removed, and the
    coverage before and after). Guarded like v2/v4/v5/v8: a database that already has the table from before
    these columns existed gets them added, and one that has no table yet gets it, with the columns, from the
    current db/schema.sql."""
    db_invariant.bootstrap(conn)
    existing = {row[1] for row in conn.execute("PRAGMA table_info(imports)")}
    for name, declaration in _V9_IMPORT_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE imports ADD COLUMN {name} {declaration}")
    conn.commit()


def _migrate_v10_stamp_imported_source(conn: sqlite3.Connection) -> None:
    """Give every imported measurement an authoritative source. A row an importer wrote with no source of
    its own takes the importer's name, so day totals from different importers are no longer one
    unattributed group that the projection summed together; the projection is then rebuilt, which corrects
    days that were double-counted. Rows with no importer (manual logs) are left alone. The rebuild runs
    every time this migration does, so a run interrupted after the stamping still ends rebuilt.
    """
    db_invariant.bootstrap(conn)
    unstamped = conn.execute(
        "SELECT 1 FROM measurements WHERE source IS NULL AND importer IS NOT NULL LIMIT 1"
    ).fetchone()
    if unstamped:
        # Triggers are down for the one bulk UPDATE; repair() below recomputes the whole projection.
        db_invariant.drop_triggers(conn)
        try:
            conn.execute("UPDATE measurements SET source = importer WHERE source IS NULL AND importer IS NOT NULL")
            conn.commit()
        finally:
            db_invariant.install_triggers(conn)
    db_invariant.repair(conn)


def _migrate_v11_hrv_algorithm_provenance(conn: sqlite3.Connection) -> None:
    """Give every measurement an hrv_algorithm/source_field column (db_invariant.bootstrap adds them) and mark
    every existing hrv_ms observation 'unknown'. The algorithm of a stored value cannot be established after
    the fact: the table never recorded which provider field a value came from, and an importer or device name
    is not evidence of one (a source can write more than one HRV statistic). Re-importing a source with this
    release records the algorithm its field states, replacing the unknown rows. The projection is then
    rebuilt so no day mixes algorithms. Nothing is deleted. Runs its rebuild every time, like v10, so an
    interrupted run still ends rebuilt."""
    db_invariant.bootstrap(conn)
    pending = conn.execute(
        "SELECT 1 FROM measurements WHERE metric = ? AND hrv_algorithm IS NULL LIMIT 1", (HRV_METRIC,)
    ).fetchone()
    if pending:
        db_invariant.drop_triggers(conn)
        try:
            conn.execute(
                "UPDATE measurements SET hrv_algorithm = 'unknown' WHERE metric = ? AND hrv_algorithm IS NULL",
                (HRV_METRIC,),
            )
            conn.commit()
        finally:
            db_invariant.install_triggers(conn)
    db_invariant.repair(conn)


def _migrate_v12_create_sync_state_table(conn: sqlite3.Connection) -> None:
    """Create sync_state, the per-(provider, stream) cursor table of the live sync connectors (connectors/).
    Its DDL lives in db/schema.sql like every other table's, so this runs the same idempotent bootstrap() that
    ensure_schema runs after the migrations; the numbered entry records that a database has the table."""
    db_invariant.bootstrap(conn)


def _migrate_v13_add_device_model(conn: sqlite3.Connection) -> None:
    """Add measurements.device_model (db_invariant.bootstrap adds it). Existing rows stay NULL: the table never
    recorded a device model, and a source or importer name is not evidence of one. Re-importing an export that
    states a model fills it in. The projection does not read the column, so nothing is rebuilt."""
    db_invariant.bootstrap(conn)


MIGRATIONS: list[tuple[int, str, Callable[[sqlite3.Connection], None]]] = [
    (1, "create daily_metrics table", _migrate_v1_create_table),
    (2, "add weight_kg, workout_minutes, mood, water_ml columns", _migrate_v2_add_weight_workout_mood_water),
    (3, "create measurements table", _migrate_v3_create_measurements_table),
    (4, "add importer, imported_at provenance columns to measurements", _migrate_v4_add_measurement_provenance_columns),
    (5, "add heart_rate, hrv_ms columns", _migrate_v5_add_heart_rate_hrv_columns),
    (6, "create workout_sessions table", _migrate_v6_create_workout_sessions_table),
    (
        7,
        "project daily_metrics from measurements (retires the wide per-metric-column table)",
        _migrate_v7_project_daily_metrics_from_measurements,
    ),
    (
        8,
        "resolve one source per (metric, day) in the daily_metrics projection; add source_priority",
        _migrate_v8_resolve_sources_in_projection,
    ),
    (9, "add import audit columns to imports", _migrate_v9_add_import_audit_columns),
    (
        10,
        "stamp imported measurements with their importer as source; rebuild the projection",
        _migrate_v10_stamp_imported_source,
    ),
    (
        11,
        "record hrv_algorithm/source_field per measurement; mark existing HRV unknown; rebuild the projection",
        _migrate_v11_hrv_algorithm_provenance,
    ),
    (12, "create sync_state table for live sync connectors", _migrate_v12_create_sync_state_table),
    (13, "add device_model to measurements; existing rows stay NULL", _migrate_v13_add_device_model),
]

SCHEMA_VERSION = MIGRATIONS[-1][0]

# Guardrails for read_health_data (server.py).
MAX_RANGE_DAYS = 3660  # ~10 years — a wider request is almost certainly a mistake
MAX_ROWS_RETURNED = 400  # ~13 months of daily rows; "summary" still covers the full range


# How long a writer waits for a lock before giving up, rather than
# failing immediately with "database is locked". Long enough to ride out
# a concurrent writer's transaction (log_daily_metric/clear_metric calls
# are single-row and fast), short enough that a genuinely stuck lock
# still surfaces quickly instead of hanging a tool call.
BUSY_TIMEOUT_MS = 5000


def _dir_is_writable(path: Path) -> bool:
    """Best-effort check that `path` exists (creating it if needed) and
    that a file can actually be written inside it.

    Used by default_data_dir below to tell a normal source checkout
    (writable) apart from a system-wide `pip install`, where this
    project's files live inside site-packages and an ordinary user has
    no permission to write there.
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path):
            pass
        return True
    except OSError:
        return False


def _user_data_dir() -> Path:
    """A per-user data directory, following each platform's usual
    convention. Used as the fallback default database location when the
    source-checkout convention (a data/ folder next to server.py) isn't
    writable.
    """
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        return Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    xdg_data_home = os.environ.get("XDG_DATA_HOME")
    return Path(xdg_data_home) if xdg_data_home else Path.home() / ".local" / "share"


def default_data_dir(base_dir: Path) -> Path:
    """Pick a sensible default directory for the health database.

    Prefers `data/` next to base_dir (the documented source-checkout
    layout, and what CI expects). Falls back to a per-user data directory
    — e.g. ~/.local/share/quantified-self-mcp on Linux — when that isn't
    writable, which is the common case for a system-wide `pip install`:
    base_dir then points inside site-packages, which ordinary users can't
    write to. Either way, HEALTH_DB_PATH or --db-path still override this
    entirely.
    """
    source_checkout_dir = base_dir / "data"
    # An installed package must not keep data inside its own environment: a virtualenv's (or uv/pipx
    # tool's) site-packages is writable, but upgrading or rebuilding the environment can delete it. A
    # database an earlier release already created there stays in use, so nothing appears to vanish.
    if {"site-packages", "dist-packages"} & set(base_dir.parts):
        if (source_checkout_dir / "health.db").is_file():
            return source_checkout_dir
        return _user_data_dir() / "quantified-self-mcp"
    if _dir_is_writable(source_checkout_dir):
        return source_checkout_dir
    return _user_data_dir() / "quantified-self-mcp"


# ---------------------------------------------------------------------------
# Demo database recognition
# ---------------------------------------------------------------------------

# The file name `quantified-self-init-db --demo` records in the `imports` table.
DEMO_SOURCE_FILE = "quantified-self-demo.csv"

# Tables that hold configuration seeded by the schema, not anything a person recorded.
_SEEDED_TABLES = frozenset({"aggregation_rules", "source_priority", "sqlite_sequence"})


def has_recorded_data(conn: sqlite3.Connection) -> bool:
    """Whether any non-configuration table holds a row. Read-only."""
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return any(
        conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone() is not None
        for table in tables
        if table not in _SEEDED_TABLES
    )


def is_demo_only(conn: sqlite3.Connection) -> bool:
    """Whether everything recorded came from --demo. False when in doubt. Read-only."""

    def count(query: str, *params: str) -> int:
        return int(conn.execute(query, params).fetchone()[0])

    try:
        return (
            count("SELECT COUNT(*) FROM imports WHERE source_file = ?", DEMO_SOURCE_FILE) > 0
            and count("SELECT COUNT(*) FROM imports WHERE source_file IS NOT ?", DEMO_SOURCE_FILE) == 0
            and count("SELECT COUNT(*) FROM measurements WHERE importer IS NOT 'csv'") == 0
            and count("SELECT COUNT(*) FROM workout_sessions") == 0
            and count("SELECT COUNT(*) FROM sync_state") == 0
        )
    except db_error_types():
        return False


# ---------------------------------------------------------------------------
# Database encryption (optional)
# ---------------------------------------------------------------------------
#
# Plain SQLite (the default, and everything above this point) stores
# health.db as an ordinary, unencrypted file — readable by anything with
# filesystem access to it, same as any other file on disk. See README.md
# for why OS-level full-disk encryption (FileVault, BitLocker, LUKS) is
# the recommended baseline regardless, and is enough for most people on
# a single-user machine.
#
# For the additional case of an at-rest-encrypted *database file itself*
# (e.g. the file might be synced to a cloud drive, or the machine is
# shared), set HEALTH_DB_PASSPHRASE and install the optional sqlcipher3
# package (`pip install sqlcipher3-binary`, or `pip install
# quantified-self-mcp[encryption]`). Everything below is a no-op — same
# plain sqlite3 as always — unless that env var is set.

DB_PASSPHRASE_ENV = "HEALTH_DB_PASSPHRASE"

try:
    import sqlcipher3 as _sqlcipher
except ImportError:
    _sqlcipher = None


def encryption_available() -> bool:
    """Whether the optional sqlcipher3 package is installed — i.e.
    whether HEALTH_DB_PASSPHRASE can actually be used right now. Exposed
    for init_db.py/server.py to give a clear, specific error message up
    front rather than an obscure one from wherever the first query happens
    to run.
    """
    return _sqlcipher is not None


def _db_passphrase() -> str | None:
    return os.environ.get(DB_PASSPHRASE_ENV) or None


def _db_module():
    """Which DB-API module every connection in this file goes through:
    the standard library's sqlite3 (the default, unencrypted), or
    sqlcipher3 if HEALTH_DB_PASSPHRASE is set. Raises with a specific,
    actionable message if a passphrase is configured but sqlcipher3 isn't
    installed — silently falling back to a plaintext connection instead
    would be a dangerous way to fail for a security setting.
    """
    if _db_passphrase() is None:
        return sqlite3
    if _sqlcipher is None:
        raise RuntimeError(
            f"{DB_PASSPHRASE_ENV} is set, but the sqlcipher3 package needed to open an "
            "encrypted database isn't installed. Install it with `pip install "
            "sqlcipher3-binary` (or `pip install quantified-self-mcp[encryption]`), or "
            f"unset {DB_PASSPHRASE_ENV} to use a plain, unencrypted database instead."
        )
    return _sqlcipher


def row_class() -> type:
    """The Row class matching whichever DB-API module is currently active
    (see _db_module) — sqlite3.Row for a plain database, sqlcipher3's own
    Row for an encrypted one. The two aren't interchangeable: sqlite3.Row
    rejects a sqlcipher3 cursor outright (a C-level type check), so any
    code setting `conn.row_factory` on a connection from this module must
    use row_class() rather than hardcoding sqlite3.Row.
    """
    return _db_module().Row


def db_error_types() -> tuple[type[Exception], ...]:
    """Exception classes to catch for "something went wrong talking to
    the database", matching whichever module is currently active (see
    _db_module). sqlite3 and sqlcipher3 don't share an exception
    hierarchy — sqlcipher3.dbapi2.Error is not a sqlite3.Error subclass —
    so code that only ever caught sqlite3.Error would let a database
    problem escape as an unhandled exception whenever encryption is on.
    Always includes sqlite3.Error even when encrypted, since a handful of
    error paths (e.g. a plain sqlite3.Error raised directly by this
    module's own code, not the driver) can still occur either way.
    """
    module = _db_module()
    return (sqlite3.Error,) if module is sqlite3 else (sqlite3.Error, module.Error)


def _escape_pragma_string(value: str) -> str:
    # SQLite/SQLCipher PRAGMA statements don't accept bound (?) parameters
    # — the value has to be embedded directly into the SQL text. Escaping
    # this the same way a SQL string literal would be (doubling any single
    # quote) keeps a passphrase containing a quote from breaking out of
    # the literal, the same concern parameterization would normally cover.
    return value.replace("'", "''")


def _apply_encryption_key(conn: sqlite3.Connection, module, db_path: Any) -> None:
    """If HEALTH_DB_PASSPHRASE is set, key `conn` with it and immediately
    verify the key actually works (a wrong passphrase, or opening a
    plaintext file as if it were encrypted, doesn't fail until the first
    real read otherwise — surfacing that here, in the shared connection
    path, gives one clear error instead of a confusing failure wherever
    the first query happens to be).
    """
    passphrase = _db_passphrase()
    if passphrase is None:
        return
    conn.execute(f"PRAGMA key = '{_escape_pragma_string(passphrase)}'")
    try:
        conn.execute("SELECT count(*) FROM sqlite_master")
    except module.DatabaseError as exc:
        conn.close()
        raise RuntimeError(
            f"Could not open the encrypted database at {db_path}: wrong "
            f"{DB_PASSPHRASE_ENV}, or this file isn't a SQLCipher database ({exc})"
        ) from exc


def _create_owner_only(db_path: Any) -> None:
    """Create an empty database file readable by its owner only (0600) if there is none yet. SQLite makes the
    -wal and -shm files with the main file's permissions, and an empty file is a valid new database, so a database
    created here is private whatever the umask. An existing file is never touched (its mode is the user's choice)."""
    name = str(db_path)
    if not name or name == ":memory:" or name.startswith("file:"):
        return
    try:
        os.close(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except OSError:
        pass  # exists already, or not creatable: SQLite reports the real problem when it opens the file


def connect_writable(db_path: Any) -> sqlite3.Connection:
    """Open db_path for writing, with a busy_timeout set so a momentary
    lock from a concurrent writer causes a short wait instead of an
    immediate error. Used by every writer: init_db.py, log_daily_metric,
    clear_metric, and schema initialization at server start-up.

    Transparently encrypted via SQLCipher if HEALTH_DB_PASSPHRASE is set
    — see "Database encryption" above this function.
    """
    module = _db_module()
    _create_owner_only(db_path)
    conn = module.connect(str(db_path))
    _apply_encryption_key(conn, module, db_path)
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return conn


@contextmanager
def readonly_connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open db_path read-only so the caller cannot write to it.

    SQLite's URI mode=ro refuses writes at the file level, and PRAGMA query_only refuses them again at the SQL
    level. There is no writable fallback: a database that cannot be opened read-only (missing, or holding a hot
    rollback journal that needs recovery) raises the driver's error. Recovery is a write, so it belongs to
    initialization (ensure_schema) or a write operation. A WAL database left by a crashed writer opens normally.

    Never creates the file, runs DDL or migrates. row_factory is set to row_class() (see there for why this
    matters when the database is encrypted), and the connection is closed on every path.
    """
    db_path = Path(db_path)
    module = _db_module()
    conn = module.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        _apply_encryption_key(conn, module, db_path)
        conn.execute("PRAGMA query_only = ON")
        conn.row_factory = row_class()
        yield conn
    finally:
        conn.close()


# How long one process waits for another to finish initializing the schema. Longer than BUSY_TIMEOUT_MS
# because a migration that rebuilds the projection of a large database can take a while.
SCHEMA_LOCK_TIMEOUT_S = 120


@contextmanager
def _schema_lock(conn: sqlite3.Connection) -> Iterator[None]:
    """Let one thread or process at a time initialize a database file: migrations are check-then-ALTER sequences
    that two concurrent starts could otherwise both run. The lock is an exclusive transaction on the empty
    side file `<database>.init-lock`, so it works on every platform and is released if the holder dies.
    An in-memory database has no file and is not locked."""
    path = next((file for _seq, name, file in conn.execute("PRAGMA database_list") if name == "main" and file), None)
    if path is None:
        yield
        return
    _create_owner_only(path + ".init-lock")
    lock = sqlite3.connect(path + ".init-lock", timeout=SCHEMA_LOCK_TIMEOUT_S, isolation_level=None)
    try:
        lock.execute("BEGIN EXCLUSIVE")
        yield
    finally:
        lock.close()  # closing rolls back, which releases the lock


_PROJECTION_TRIGGERS = frozenset({"trg_measurements_ai", "trg_measurements_au", "trg_measurements_ad"})


def _recover_projection(conn: sqlite3.Connection) -> None:
    """Rebuild daily_metrics if an interrupted write left it behind measurements (SEC-002).

    A consistent database is only read. Otherwise wait for any running import (which is inconsistent only
    until it finishes) and let db_invariant.recover check again under SQLite's write lock. Raises
    db_invariant.ProjectionRecoveryError, having changed nothing, if it cannot be rebuilt."""
    if not db_invariant.needs_recovery(conn):
        return
    with _import_lock(conn):
        # Without fcntl (Windows) there is no import lock, so allow a long wait for SQLite's own.
        conn.execute(f"PRAGMA busy_timeout = {SCHEMA_LOCK_TIMEOUT_S * 1000}")
        try:
            if db_invariant.recover(conn):
                logger.warning("daily_metrics did not match measurements; rebuilt it.")
        finally:
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")


def ensure_write_ready(conn: sqlite3.Connection) -> None:
    """For write operations. Initialization belongs to server start-up, so this only checks, and calls
    ensure_schema when the database is not usable for a write: not yet initialized or older than this release
    (created or restored after start-up), or missing a projection trigger (a bulk load killed between dropping
    and reinstalling them). A healthy database is not touched. ensure_schema also rebuilds a stale projection. With
    all triggers present this check does not look for one: that waits for the next ensure_schema."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        return
    installed = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    if version < SCHEMA_VERSION or not _PROJECTION_TRIGGERS <= installed:
        ensure_schema(conn)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Bring `conn`'s schema up to SCHEMA_VERSION, running whichever
    migrations in MIGRATIONS haven't been applied yet.

    Tracked via SQLite's own `PRAGMA user_version` — an integer stored in
    the database file itself, so no separate migrations table is needed.
    A brand-new database starts at 0, so every migration runs. A database
    from before this versioning existed is also at 0 despite already
    having some (or all) of these columns; each migration function is
    itself idempotent specifically so re-running one against such a
    database is always safe — see
    test_ensure_schema_heals_version_for_a_pre_versioning_database.

    A database with a *higher* version than this code knows about (opened
    with an older release, after being upgraded by a newer one) is left
    untouched rather than guessed at — the loop below only ever applies
    migrations numbered above the current version, so this is naturally a
    no-op, but a warning is logged since it likely means an upgrade of
    this project itself is needed.

    Also switches the database to WAL journal mode (a no-op if it's a
    real file already in WAL mode, silently ignored for :memory: databases
    in tests). WAL lets read_health_data's readers proceed without
    blocking on a concurrent log_daily_metric/clear_metric write, and vice
    versa — the two only conflict if two writes land at the exact same
    instant, which busy_timeout above then covers.

    One caller at a time per database file (see _schema_lock). This is
    initialization: the server runs it at start-up, never on a read, and
    write tools reach it only through ensure_write_ready.

    Also (re)installs the measurements -> daily_metrics trigger set on
    every call, via db_invariant.bootstrap() — cheap and idempotent for
    the same reason the rest of this function is (see db/invariant.py),
    and needed on every startup, not just the one-time v7 migration that
    first creates the narrow daily_metrics table: bootstrap() is what
    keeps the triggers installed, migrations only touch table DDL.

    Finally checks daily_metrics against measurements and rebuilds it if they
    disagree (see _recover_projection); raises rather than returning with an
    inconsistent projection.

    Safe to call on every startup/import — every migration is a
    no-op once already applied, and user_version already at SCHEMA_VERSION
    is the common case. Requires a writable connection; commits before
    returning.
    """
    with _schema_lock(conn):
        conn.execute("PRAGMA journal_mode = WAL")
        current_version = conn.execute("PRAGMA user_version").fetchone()[0]
        if current_version > SCHEMA_VERSION:
            logger.warning(
                "Database schema version %d is newer than this version of quantified-self-mcp expects (%d); "
                "leaving it as-is. You may need to upgrade quantified-self-mcp.",
                current_version,
                SCHEMA_VERSION,
            )
            return
        for version, _description, migrate in MIGRATIONS:
            if version <= current_version:
                continue
            migrate(conn)
            # Not parameterized: PRAGMA doesn't accept bound parameters, and
            # `version` is always one of our own MIGRATIONS entries, never
            # user input.
            conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
        db_invariant.bootstrap(conn)
        _recover_projection(conn)


# Sentinel `measurements.source` value for a row written by
# upsert_daily_metric_measurements — i.e. a direct "this is the day's
# total" declaration (log_daily_metric), as opposed to a granular
# log_measurement reading or an importer-tagged row (measurements.importer
# is set instead, for those). Lets get_metric_provenance/clear_daily_metric
# tell a manually-declared daily total apart from everything else backing
# a given day's aggregated value.
DAILY_LOG_SOURCE = "daily-log"


def upsert_daily_metric_measurements(conn: sqlite3.Connection, day: str, metrics: dict[str, Any]) -> None:
    """Write one or more metrics as `day`'s manually-declared total,
    replacing any prior daily-log value for the same (metric, day) —
    the measurements-layer equivalent of the old upsert_metrics' upsert-
    by-date behavior, now that daily_metrics is a trigger-maintained
    projection over measurements rather than a table written to
    directly (see db/schema.sql, db/invariant.py).

    Each metric is tagged source=DAILY_LOG_SOURCE, distinguishing it from
    an ad hoc log_measurement reading (which should accumulate, not
    overwrite) or an importer's rows (which carry `importer` instead) —
    see clear_daily_metric, which removes it (and anything else backing
    that day's value for that metric). Metrics not present in `metrics`
    are left untouched, matching the old "leaves unmentioned columns
    untouched" contract. Requires a writable connection; commits before
    returning. Used by server.py's log_daily_metric tool.
    """
    if not metrics:
        return
    timestamp = f"{day}T12:00:00"
    try:
        for metric, value in metrics.items():
            conn.execute(
                "DELETE FROM measurements WHERE metric = :metric AND date(timestamp) = :day AND source = :source",
                {"metric": metric, "day": day, "source": DAILY_LOG_SOURCE},
            )
            # A manually declared HRV value names no algorithm, so it is stored as unknown.
            conn.execute(
                "INSERT INTO measurements (timestamp, metric, value, source, hrv_algorithm) "
                "VALUES (:timestamp, :metric, :value, :source, :hrv_algorithm)",
                {
                    "timestamp": timestamp,
                    "metric": metric,
                    "value": value,
                    "source": DAILY_LOG_SOURCE,
                    "hrv_algorithm": db_invariant.normalize_hrv_algorithm(metric, None),
                },
            )
        conn.commit()
    except Exception:
        # All-or-nothing: without this, the metrics already written stay pending in the open
        # transaction and the caller's next commit() persists a partial update.
        conn.rollback()
        raise


def clear_daily_metric(conn: sqlite3.Connection, day: str, metric: str) -> int:
    """Delete every measurements row for (metric, day) — i.e. every
    observation behind that day's current daily_metrics value for that
    metric, not just one written by upsert_daily_metric_measurements.
    The AFTER DELETE trigger then removes the daily_metrics projection
    row for that key once no measurements remain (see db/schema.sql) —
    nothing here touches daily_metrics directly.

    This is intentionally broader than the old `UPDATE daily_metrics SET
    <field> = NULL`: if granular log_measurement readings or imported
    rows also exist for that day/metric, they're cleared too, so the
    metric genuinely goes back to "nothing recorded" rather than falling
    back to a blended value from whatever's left. Requires a writable
    connection; commits before returning. Returns the number of
    measurement rows deleted (0 if there was nothing to clear). Used by
    server.py's clear_metric tool.
    """
    cursor = conn.execute(
        "DELETE FROM measurements WHERE metric = :metric AND date(timestamp) = :day",
        {"metric": metric, "day": day},
    )
    conn.commit()
    return cursor.rowcount


def daily_metrics_wide(
    conn: sqlite3.Connection, metrics: list[str], start: str | None = None, end: str | None = None
) -> list[dict[str, Any]]:
    """Pivot the narrow (date, metric, value) daily_metrics projection
    (see db/schema.sql) into the one-row-per-date, one-column-per-metric
    shape the table itself had before the measurements/daily_metrics
    invariant work — what server.py's tools return.

    `metrics` fixes both which columns come back and their order; a date
    with no value for a given requested metric gets NULL for that
    column, same as before. A date with no row for *any* requested
    metric is simply absent from the result (matching the old "only
    dates with at least one recorded metric appear" contract) — pass
    start == end for a single date's row (absent from the result if that
    date has none of the requested metrics). start/end (inclusive,
    YYYY-MM-DD) optionally bound the date range; omit both for every
    date that has at least one of the requested metrics, unbounded.
    Read-only.
    """
    if not metrics:
        raise ValueError("daily_metrics_wide requires at least one metric")
    params: dict[str, Any] = {f"m{i}": metric for i, metric in enumerate(metrics)}
    pivot_cols = ",\n        ".join(
        f"MAX(CASE WHEN metric = :m{i} THEN value END) AS {metric}" for i, metric in enumerate(metrics)
    )
    clauses = ["metric IN (" + ", ".join(f":m{i}" for i in range(len(metrics))) + ")"]
    if start is not None:
        clauses.append("date >= :start")
        params["start"] = start
    if end is not None:
        clauses.append("date <= :end")
        params["end"] = end
    where = " AND ".join(clauses)
    cursor = conn.cursor()
    cursor.row_factory = row_class()
    rows = cursor.execute(
        f"SELECT date,\n        {pivot_cols}\n        FROM daily_metrics WHERE {where} GROUP BY date ORDER BY date",
        params,
    ).fetchall()
    return [dict(row) for row in rows]


def measurement_rows_from_daily(
    rows: list[dict[str, Any]], skip_metrics: frozenset[str] = frozenset()
) -> list[dict[str, Any]]:
    """Flatten init_db.py's per-day wide rows (one dict per date, one key
    per metric column — e.g. {"date": "2026-01-01", "steps": 8000}) into
    one measurements-table row per (date, metric): {"timestamp":
    "2026-01-01T12:00:00", "metric": "steps", "value": 8000}, the shape
    bulk_import_measurements/db_invariant.bulk_insert_measurements expect.

    A day with no value for a metric contributes no row for it, matching
    the old upsert_metrics behavior of leaving that column untouched
    rather than writing a spurious zero/NULL. `skip_metrics` excludes
    columns that already have granular per-event data elsewhere in the
    same import (e.g. an adapter's raw_measurements) — including both
    would double-count a "sum" metric under the new trigger-derived
    aggregation, since the wide row would otherwise contribute its own
    pre-aggregated total *on top of* the real per-event readings. Each
    row's timestamp is noon on its date, matching the "only a day is
    known, not a time" placeholder used elsewhere (see
    _migrate_v7_project_daily_metrics_from_measurements).
    """
    return [
        {"timestamp": f"{row['date']}T12:00:00", "metric": metric, "value": value}
        for row in rows
        for metric, value in row.items()
        if metric != "date" and value is not None and metric not in skip_metrics
    ]


def bulk_import_measurements(
    conn: sqlite3.Connection, importer: str, rows: list[dict[str, Any]], replace: bool = False
) -> dict:
    """Load `rows` (each needing metric/value/timestamp; unit/source/
    source_type optional) into measurements tagged importer=`importer`,
    then rebuild the daily_metrics projection over them, via
    db_invariant.bulk_insert_measurements — the shared write path for
    init_db.py's CSV/adapter imports (both the day-total rows
    measurement_rows_from_daily produces and an adapter's own
    raw_measurements).

    Re-running the same import stays idempotent by default, matching
    init_db.py's documented "safe to re-run" contract: any existing row
    for a (metric, date) this batch also touches is deleted first, so
    reloading an unchanged source file doesn't double-count into a "sum"
    metric. It is also incremental: a (metric, day) whose rows already match
    what this batch holds is left exactly as it is, so only new or changed
    days are written (see import_measurements, which also reports the counts).
    replace=True additionally drops this importer's rows for dates the batch
    no longer has. Either way, only rows tagged with this importer are ever
    touched — manually logged measurements (log_measurement,
    upsert_daily_metric_measurements) and other importers' rows are
    untouched. Requires a writable connection. Returns the
    db_invariant.verify() result after rebuilding.
    """
    return import_measurements(conn, importer, rows, replace)["verify"]


# Deleting one importer's rows for one (metric, day). `substr(timestamp, 1, 10) = :day` alone matches no index, so
# SQLite scanned every row of the metric once per stale key: a re-import that changed a few hundred days of a
# million-row database spent over 70% of its time here. The timestamp range lets idx_measurements_metric_timestamp
# seek straight to the day; the original predicate stays as an exact filter, so the rows deleted are unchanged.
_PURGE_STALE_DAY_SQL = (
    "DELETE FROM measurements "
    "WHERE importer = :importer AND metric = :metric "
    "AND timestamp >= :day AND timestamp < :upper AND substr(timestamp, 1, 10) = :day"
)
_PURGE_STALE_DAY_UNBOUNDED_SQL = (
    "DELETE FROM measurements WHERE importer = :importer AND metric = :metric AND substr(timestamp, 1, 10) = :day"
)


def _prefix_upper_bound(day: str) -> str | None:
    """The smallest string above every string that starts with `day`: `day` with its last character incremented.
    None when there is no safe one (an empty key, or a last character too high to increment as UTF-8 text);
    the caller then uses the unbounded statement."""
    if not day or ord(day[-1]) >= 0xD000:
        return None
    return day[:-1] + chr(ord(day[-1]) + 1)


@contextmanager
def _import_lock(conn: sqlite3.Connection) -> Iterator[None]:
    """Hold an exclusive advisory lock on `<database>.import-lock` while one import compares and writes.

    import_measurements reads what the importer already stored, decides what is new, and only then takes SQLite's
    write lock. Two imports running at once (two terminals, or an importer and a sync job) could therefore both
    decide every row is new and both insert it. Serialising them makes the second compare against the first's
    committed rows. A database with no file (in-memory) or a platform without fcntl is not locked."""
    path = next((file for _seq, name, file in conn.execute("PRAGMA database_list") if name == "main" and file), None)
    if path is None or fcntl is None:
        yield
        return
    fd = os.open(path + ".import-lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing releases the lock


def import_measurements(
    conn: sqlite3.Connection, importer: str, rows: list[dict[str, Any]], replace: bool = False
) -> dict[str, Any]:
    """Incrementally load `rows` for `importer` (semantics documented on _import_measurements_locked), one import
    at a time per database file."""
    with _import_lock(conn):
        return _import_measurements_locked(conn, importer, rows, replace)


def _import_measurements_locked(
    conn: sqlite3.Connection, importer: str, rows: list[dict[str, Any]], replace: bool = False
) -> dict[str, Any]:
    """Incrementally load `rows` as bulk_import_measurements does, and report what changed.

    The unit of comparison is a (metric, day) for this importer. A key the importer has no rows for is
    *added*. A key whose stored rows match the batch's rows for it (same timestamps, values, units,
    sources) is *unchanged* and not touched, so ids and imported_at keep recording when it was first
    imported. A key whose rows differ is *updated*: its stored rows are replaced by the batch's. With
    replace=True, keys the importer has stored but the batch no longer has are *removed*. Counts are in
    measurement rows; "updated" counts the batch's rows for the replaced keys. An unsupported metric
    raises ValueError before anything is compared or changed, and the writes share one transaction, so a
    failure leaves rows and projection exactly as they were.

    Returns {"seen", "added", "updated", "unchanged", "removed", "verify"}; verify is the
    db_invariant.verify() result after rebuilding.
    """
    imported_at = datetime.now().isoformat(timespec="seconds")
    # A row with no source of its own is stamped with the importer's name, so day totals from two
    # importers stay distinguishable and are resolved by source_priority, rather than being summed
    # together as one unattributed group.
    # An hrv_ms row's algorithm is normalised here (none named -> 'unknown') so it is part of what is compared:
    # re-importing a source whose rows were stored as unknown, now that the importer records the algorithm
    # its field states, replaces them rather than calling them unchanged.
    tagged = [
        {
            **row,
            "source": row.get("source") or importer,
            "importer": importer,
            "imported_at": row.get("imported_at", imported_at),
            "hrv_algorithm": db_invariant.normalize_hrv_algorithm(row["metric"], row.get("hrv_algorithm")),
            "source_field": row.get("source_field"),
            "device_model": row.get("device_model"),
        }
        for row in rows
    ]
    db_invariant.assert_metrics_supported(conn, tagged)

    def fingerprint(
        timestamp: Any, value: Any, unit: Any, source: Any, source_type: Any, algorithm: Any, field: Any, model: Any
    ) -> tuple:
        return (timestamp, None if value is None else float(value), unit, source, source_type, algorithm, field, model)

    incoming: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in tagged:
        incoming.setdefault((row["metric"], row["timestamp"][:10]), []).append(row)
    stored: dict[tuple[str, str], list[tuple]] = {}
    for metric, day, *rest in conn.execute(
        "SELECT metric, substr(timestamp, 1, 10), timestamp, value, unit, source, source_type, hrv_algorithm, "
        "source_field, device_model FROM measurements WHERE importer = ?",
        (importer,),
    ):
        stored.setdefault((metric, day), []).append(fingerprint(*rest))

    added = updated = unchanged = 0
    to_insert: list[dict[str, Any]] = []
    replaced_keys: set[tuple[str, str]] = set()
    for key, key_rows in incoming.items():
        old = stored.get(key)
        new = [
            fingerprint(
                r["timestamp"],
                r["value"],
                r.get("unit"),
                r.get("source"),
                r.get("source_type"),
                r["hrv_algorithm"],
                r["source_field"],
                r["device_model"],
            )
            for r in key_rows
        ]
        if old is None:
            added += len(key_rows)
        elif Counter(old) == Counter(new):
            unchanged += len(key_rows)
            continue
        else:
            updated += len(key_rows)
            replaced_keys.add(key)
        to_insert.extend(key_rows)
    dropped_keys = {key for key in stored if key not in incoming} if replace else set()
    removed = sum(len(stored[key]) for key in dropped_keys)
    stale_keys = replaced_keys | dropped_keys

    def purge_stale(c: sqlite3.Connection) -> None:
        keys = [(metric, day, _prefix_upper_bound(day)) for metric, day in sorted(stale_keys)]
        c.executemany(
            _PURGE_STALE_DAY_SQL,
            [{"importer": importer, "metric": m, "day": d, "upper": hi} for m, d, hi in keys if hi is not None],
        )
        c.executemany(
            _PURGE_STALE_DAY_UNBOUNDED_SQL,
            [{"importer": importer, "metric": m, "day": d} for m, d, hi in keys if hi is None],
        )

    # Deletes and inserts share one transaction inside bulk_insert_measurements,
    # so an invalid batch (or a failure mid-insert) leaves the importer's
    # previous rows and the projection untouched.
    verify = db_invariant.bulk_insert_measurements(conn, to_insert, before_insert=purge_stale if stale_keys else None)
    return {
        "seen": len(tagged),
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "removed": removed,
        "verify": verify,
    }


# ---------------------------------------------------------------------------
# Import history and data freshness
# ---------------------------------------------------------------------------

DEFAULT_STALE_AFTER_DAYS = 2
MAX_GAPS_REPORTED = 10
IMPORT_COLUMNS = (
    "id",
    "importer",
    "source_file",
    "source_sha256",
    "status",
    "started_at",
    "finished_at",
    "rows_loaded",
    "rows_skipped",
    "measurements_written",
    "records_seen",
    "records_added",
    "records_updated",
    "records_unchanged",
    "records_removed",
    "coverage_before_start",
    "coverage_before_end",
    "coverage_after_start",
    "coverage_after_end",
    "error",
)


def file_sha256(path: Any) -> str:
    """SHA-256 of a file, read in 1 MiB chunks."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def dataset_coverage(conn: sqlite3.Connection) -> tuple[str | None, str | None]:
    """Earliest and latest day with data in daily_metrics, across all metrics; (None, None) when empty."""
    row = conn.execute("SELECT MIN(date), MAX(date) FROM daily_metrics").fetchone()
    return (row[0], row[1])


def record_import_start(
    conn: sqlite3.Connection,
    importer: str,
    source_path: Any,
    coverage_before: tuple[str | None, str | None] | None = None,
) -> int:
    """Insert a 'running' row in `imports` and commit it, so it survives a
    crash mid-import and is visible as an interrupted run. Returns its id.
    Stores the file's name and SHA-256, never its full path, and the dataset
    coverage (earliest, latest day) from before the import when given."""
    try:
        sha256 = file_sha256(source_path)
    except OSError:
        sha256 = None
    before_start, before_end = coverage_before or (None, None)
    cursor = conn.execute(
        "INSERT INTO imports (importer, source_file, source_sha256, status, started_at, "
        "coverage_before_start, coverage_before_end) "
        "VALUES (:importer, :source_file, :source_sha256, 'running', :started_at, "
        ":coverage_before_start, :coverage_before_end)",
        {
            "importer": importer,
            "source_file": Path(source_path).name,
            "source_sha256": sha256,
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "coverage_before_start": before_start,
            "coverage_before_end": before_end,
        },
    )
    conn.commit()
    return int(cursor.lastrowid or 0)


def record_import_finish(
    conn: sqlite3.Connection,
    import_id: int,
    status: str,
    *,
    rows_loaded: int | None = None,
    rows_skipped: int | None = None,
    measurements_written: int | None = None,
    error: str | None = None,
    records_seen: int | None = None,
    records_added: int | None = None,
    records_updated: int | None = None,
    records_unchanged: int | None = None,
    records_removed: int | None = None,
    coverage_after: tuple[str | None, str | None] | None = None,
) -> None:
    """Mark an import run 'succeeded' or 'failed' and commit."""
    if status not in ("succeeded", "failed"):
        raise ValueError(f"status must be 'succeeded' or 'failed', got {status!r}")
    after_start, after_end = coverage_after or (None, None)
    conn.execute(
        "UPDATE imports SET status = :status, finished_at = :finished_at, rows_loaded = :rows_loaded, "
        "rows_skipped = :rows_skipped, measurements_written = :measurements_written, error = :error, "
        "records_seen = :records_seen, records_added = :records_added, records_updated = :records_updated, "
        "records_unchanged = :records_unchanged, records_removed = :records_removed, "
        "coverage_after_start = :coverage_after_start, coverage_after_end = :coverage_after_end "
        "WHERE id = :id",
        {
            "id": import_id,
            "status": status,
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "rows_loaded": rows_loaded,
            "rows_skipped": rows_skipped,
            "measurements_written": measurements_written,
            "error": error[:300] if error else None,
            "records_seen": records_seen,
            "records_added": records_added,
            "records_updated": records_updated,
            "records_unchanged": records_unchanged,
            "records_removed": records_removed,
            "coverage_after_start": after_start,
            "coverage_after_end": after_end,
        },
    )
    conn.commit()


def list_imports(conn: sqlite3.Connection, limit: int = 5) -> list[dict[str, Any]]:
    """The most recent import runs, newest first, as plain dicts."""
    rows = conn.execute(
        f"SELECT {', '.join(IMPORT_COLUMNS)} FROM imports ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(zip(IMPORT_COLUMNS, tuple(row), strict=True)) for row in rows]


def compute_data_status(
    conn: sqlite3.Connection,
    today: date,
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS,
    exclude_metrics: Any = (),
) -> dict[str, Any]:
    """Classify how current the database is, from daily_metrics and imports.

    status is one of NO_DATA, IMPORT_FAILED, STALE, INCOMPLETE, CURRENT,
    checked in that order. IMPORT_FAILED means the most recent import run
    failed or never finished. STALE means the latest day with data trails
    `today` by more than `stale_after_days`. INCOMPLETE means days with no
    data at all lie inside the coverage window (see gap_count). A day counts
    as covered if any metric not in `exclude_metrics` has a value that day.
    Read-only.
    """
    excluded = sorted(exclude_metrics)
    where = ""
    if excluded:
        where = " WHERE metric NOT IN (" + ", ".join("?" for _ in excluded) + ")"
    query = f"SELECT DISTINCT date FROM daily_metrics{where} ORDER BY date"
    observed = [row[0] for row in conn.execute(query, excluded)]

    gaps: list[dict[str, Any]] = []
    if observed:
        previous = date.fromisoformat(observed[0])
        for text in observed[1:]:
            current = date.fromisoformat(text)
            missing = (current - previous).days - 1
            if missing > 0:
                gaps.append(
                    {
                        "start": (previous + timedelta(days=1)).isoformat(),
                        "end": (current - timedelta(days=1)).isoformat(),
                        "days": missing,
                    }
                )
            previous = current

    latest_data = observed[-1] if observed else None
    days_behind = max(0, (today - date.fromisoformat(latest_data)).days) if latest_data else None
    recent = list_imports(conn, limit=1)
    latest_import = recent[0] if recent else None
    last_ok = conn.execute(
        "SELECT importer, finished_at FROM imports WHERE status = 'succeeded' ORDER BY id DESC LIMIT 1"
    ).fetchone()

    reason: str | None
    action: str | None
    if latest_data is None:
        status, reason, action = "NO_DATA", "no_data_imported", "import_source"
    elif latest_import is not None and latest_import["status"] != "succeeded":
        reason = "import_failed" if latest_import["status"] == "failed" else "import_interrupted"
        status, action = "IMPORT_FAILED", "rerun_import"
    elif days_behind is not None and days_behind > stale_after_days:
        status, reason, action = "STALE", "latest_data_older_than_threshold", "import_latest_source"
    elif gaps:
        status, reason, action = "INCOMPLETE", "gaps_in_coverage", "review_gaps"
    else:
        status, reason, action = "CURRENT", None, None

    return {
        "status": status,
        "reason": reason,
        "action": action,
        "as_of": today.isoformat(),
        "latest_data": latest_data,
        "days_behind": days_behind,
        "stale_after_days": stale_after_days,
        "coverage": {"start": observed[0] if observed else None, "end": latest_data},
        "days_with_data": len(observed),
        "gap_count": len(gaps),
        "missing_days": sum(gap["days"] for gap in gaps),
        "gaps": gaps[-MAX_GAPS_REPORTED:],
        "source": last_ok[0] if last_ok else None,
        "last_successful_import": last_ok[1] if last_ok else None,
        "latest_import": latest_import,
    }


class InvalidTimestampError(ValueError):
    """A measurement timestamp SQLite cannot bucket to a calendar day."""


def insert_measurement(
    conn: sqlite3.Connection,
    timestamp: str,
    metric: str,
    value: float,
    unit: str | None = None,
    source: str | None = None,
    source_type: str | None = None,
    importer: str | None = None,
    imported_at: str | None = None,
    hrv_algorithm: str | None = None,
    source_field: str | None = None,
    device_model: str | None = None,
) -> int:
    """Insert one raw measurement row and return its id.

    Always inserts a new row rather than upserting by date — a day can
    have many measurements of the same metric (multiple workouts,
    repeated heart-rate readings, etc.). Contrast
    upsert_daily_metric_measurements, which *does* upsert (by design —
    it represents a single declared daily total, not an accumulating
    series of readings). importer/imported_at record provenance for rows written by an
    automated import (see import_adapters.py) — leave both None for a
    measurement logged directly (e.g. via the log_measurement tool).
    Requires a writable connection; commits before returning. Raises
    InvalidTimestampError, writing nothing, if SQLite's date() cannot read the
    timestamp: the projection buckets days with date(timestamp), so such a row
    would be stored but never reach daily_metrics. An hrv_ms row with no
    hrv_algorithm is stored as 'unknown'; ValueError for an invalid one (see
    db_invariant.normalize_hrv_algorithm).
    """
    algorithm = db_invariant.normalize_hrv_algorithm(metric, hrv_algorithm)
    if conn.execute("SELECT date(?)", (timestamp,)).fetchone()[0] is None:
        raise InvalidTimestampError(f"timestamp {timestamp!r} is not a valid ISO 8601 date or datetime")
    cursor = conn.execute(
        "INSERT INTO measurements (timestamp, metric, value, unit, source, source_type, importer, imported_at, "
        "hrv_algorithm, source_field, device_model) "
        "VALUES (:timestamp, :metric, :value, :unit, :source, :source_type, :importer, :imported_at, "
        ":hrv_algorithm, :source_field, :device_model)",
        {
            "hrv_algorithm": algorithm,
            "source_field": source_field,
            "device_model": device_model,
            "timestamp": timestamp,
            "metric": metric,
            "value": value,
            "unit": unit,
            "source": source,
            "source_type": source_type,
            "importer": importer,
            "imported_at": imported_at,
        },
    )
    conn.commit()
    return int(cursor.lastrowid or 0)


def _day_after(end: str) -> str | None:
    """The day after `end` as YYYY-MM-DD when `end` is a plain date, else None (a full timestamp, or text that
    is not a date, is left for the caller to compare as it always has)."""
    if len(end) != 10:
        return None
    try:
        return (date.fromisoformat(end) + timedelta(days=1)).isoformat()
    except (ValueError, OverflowError):
        return None


def query_measurements(
    conn: sqlite3.Connection,
    metric: str | None = None,
    start: str | None = None,
    end: str | None = None,
    source: str | None = None,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    """Return raw measurement rows matching the given filters, most recent
    first. start/end compare against `timestamp` lexicographically, so
    both plain dates (YYYY-MM-DD) and full ISO timestamps work; a plain-date
    end includes every reading on that day (a bare date sorts before any
    timestamp on it, so it is compared as the start of the next day). All
    filters are optional; omitting them all returns the most recent
    `limit` measurements across every metric.
    """
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if metric is not None:
        clauses.append("metric = :metric")
        params["metric"] = metric
    if start is not None:
        clauses.append("timestamp >= :start")
        params["start"] = start
    if end is not None:
        next_day = _day_after(end)
        if next_day is None:
            clauses.append("timestamp <= :end")
            params["end"] = end
        else:
            clauses.append("timestamp < :end")
            params["end"] = next_day
    if source is not None:
        clauses.append("source = :source")
        params["source"] = source
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params["limit"] = limit
    cursor = conn.cursor()
    cursor.row_factory = row_class()
    rows = cursor.execute(
        f"SELECT id, timestamp, metric, value, unit, source, source_type, importer, imported_at, created_at, "
        f"hrv_algorithm, source_field, device_model FROM measurements {where} ORDER BY timestamp DESC LIMIT :limit",
        params,
    ).fetchall()
    return [dict(row) for row in rows]


def insert_workout_session(
    conn: sqlite3.Connection,
    date: str,
    activity_type: str,
    duration_minutes: int,
    start_time: str | None = None,
    intensity: str | None = None,
    avg_heart_rate: int | None = None,
    max_heart_rate: int | None = None,
    source: str | None = None,
    notes: str | None = None,
) -> int:
    """Insert one workout_sessions row and return its id.

    Always inserts rather than upserting — a day can have more than one
    workout. `date` and `duration_minutes` are the only fields daily
    totals need; everything else is optional context that either isn't
    always known or isn't always tracked by every source. `intensity`,
    if given, must be one of WORKOUT_INTENSITIES (checked by callers
    such as server.py's log_workout_session, not here, so this stays
    usable from import_adapters.py for sources with their own scale).
    Requires a writable connection; commits before returning.
    """
    cursor = conn.execute(
        "INSERT INTO workout_sessions "
        "(date, activity_type, start_time, duration_minutes, intensity, "
        "avg_heart_rate, max_heart_rate, source, notes) "
        "VALUES (:date, :activity_type, :start_time, :duration_minutes, :intensity, "
        ":avg_heart_rate, :max_heart_rate, :source, :notes)",
        {
            "date": date,
            "activity_type": activity_type,
            "start_time": start_time,
            "duration_minutes": duration_minutes,
            "intensity": intensity,
            "avg_heart_rate": avg_heart_rate,
            "max_heart_rate": max_heart_rate,
            "source": source,
            "notes": notes,
        },
    )
    conn.commit()
    return int(cursor.lastrowid or 0)


def query_workout_sessions(
    conn: sqlite3.Connection,
    start: str | None = None,
    end: str | None = None,
    activity_type: str | None = None,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    """Return workout_sessions rows matching the given filters, most
    recent day first (then most recently inserted within a day). start/end
    compare against `date` (YYYY-MM-DD) inclusively. All filters are
    optional; omitting them all returns the most recent `limit` sessions.
    """
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if start is not None:
        clauses.append("date >= :start")
        params["start"] = start
    if end is not None:
        clauses.append("date <= :end")
        params["end"] = end
    if activity_type is not None:
        clauses.append("activity_type = :activity_type")
        params["activity_type"] = activity_type
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params["limit"] = limit
    cursor = conn.cursor()
    cursor.row_factory = row_class()
    rows = cursor.execute(
        f"SELECT id, date, activity_type, start_time, duration_minutes, intensity, "
        f"avg_heart_rate, max_heart_rate, source, notes, created_at "
        f"FROM workout_sessions {where} ORDER BY date DESC, id DESC LIMIT :limit",
        params,
    ).fetchall()
    return [dict(row) for row in rows]


def get_metric_provenance(conn: sqlite3.Connection, metric: str, day: str) -> dict[str, Any]:
    """Break one metric's measurements for one day down by source, so a
    caller can see e.g. "Apple Watch says 62, Garmin says 67" instead of
    a single blended number with no way to tell they disagreed.

    Returns {"metric", "date", "sources": [{"source", "value" (avg across
    that source's readings that day), "n", "latest_timestamp"}, ...]
    sorted by n descending, "conflict": bool}. "conflict" is True only
    when 2+ distinct non-null sources are present *and* their per-source
    totals (for metrics aggregated by sum) or per-source averages (for
    all other metrics) differ by more than CONFLICT_TOLERANCE_PCT of the
    smaller one — a single source reporting multiple similar readings is
    not a conflict. Rows with no source recorded are grouped under None.
    """
    cursor = conn.cursor()
    cursor.row_factory = row_class()
    rows = cursor.execute(
        "SELECT source, value, timestamp, hrv_algorithm FROM measurements "
        "WHERE metric = :metric AND timestamp >= :start AND timestamp < :end",
        {"metric": metric, "start": day, "end": day + "T24:00:00"},
    ).fetchall()

    # hrv_ms readings are broken down by (source, algorithm), never averaged across algorithms; every other
    # metric has a None algorithm, so it is broken down by source exactly as before.
    by_source: dict[tuple[str | None, str | None], list[tuple[float, str]]] = {}
    for row in rows:
        key = (row["source"], hrv_algorithm_of(metric, row["hrv_algorithm"]))
        by_source.setdefault(key, []).append((row["value"], row["timestamp"]))

    sources: list[dict[str, Any]] = [
        {
            "source": source,
            "value": round(sum(v for v, _ts in readings) / len(readings), 2),
            "n": len(readings),
            "latest_timestamp": max(readings, key=lambda pair: pair[1])[1],
            "hrv_algorithm": algorithm,
        }
        for (source, algorithm), readings in by_source.items()
    ]
    sources.sort(key=lambda s: int(s["n"]), reverse=True)

    # Sources only disagree about the same statistic: an SDNN and an RMSSD value differing is not a conflict
    # between sources but two different quantities, so values are compared within one algorithm at a time.
    conflict = False
    defn = METRICS.get(metric)
    for algorithm in {a for _s, a in by_source}:
        if defn is not None and defn.aggregation == "sum":
            comparison_values: list[float] = [
                float(sum(v for v, _ts in readings))
                for (source, a), readings in by_source.items()
                if source is not None and a == algorithm
            ]
        else:
            comparison_values = [
                float(s["value"]) for s in sources if s["source"] is not None and s["hrv_algorithm"] == algorithm
            ]
        if len(comparison_values) > 1:
            lo, hi = min(comparison_values), max(comparison_values)
            conflict = conflict or lo == 0 or (hi - lo) / lo > CONFLICT_TOLERANCE_PCT

    return {"metric": metric, "date": day, "sources": sources, "conflict": conflict}


# How far apart two sources' same-day averages for a metric can be before
# get_metric_provenance/resolve_source_conflicts calls it a conflict
# rather than ordinary reading-to-reading noise.
CONFLICT_TOLERANCE_PCT = 0.05


def resolve_source_conflicts(
    rows: list[dict[str, Any]], source_priority: list[str] | None = None
) -> tuple[list[dict[str, Any]], bool]:
    """Given measurement rows (as from query_measurements) for a single
    metric/day, decide which to keep when more than one source is present.

    With source_priority given, keeps only the rows from the
    highest-priority source that actually appears (first match in the
    list wins) — e.g. ["Apple Watch", "Garmin"] prefers Apple Watch data
    whenever both are present for that day. Without a priority list (or
    when none of its sources is present), falls back to the same order
    db/aggregation.py's projection uses: the source that observed the
    most distinct hours of the day, then the one with the latest
    observation, then source name (a missing source last). Hours are
    read from timestamp[11:13], which matches the projection for the
    naive timestamps the importers write. A single source (or no rows)
    is returned unchanged.
    Returns (kept_rows, conflict) — conflict is True whenever this
    function actually had to choose between 2+ distinct sources.
    """
    sources = {r.get("source") for r in rows}
    if len(sources) <= 1:
        return rows, False

    if source_priority:
        for preferred in source_priority:
            if preferred in sources:
                return [r for r in rows if r.get("source") == preferred], True

    def _stamps(source: str | None) -> list[str]:
        return [str(r.get("timestamp") or "") for r in rows if r.get("source") == source]

    # Three stable sorts, least significant first: name, then latest observation
    # (descending), then hours observed (descending).
    ordered = sorted(sources, key=lambda s: (s is None, s or ""))
    ordered.sort(key=lambda s: max(_stamps(s)), reverse=True)
    ordered.sort(key=lambda s: len({t[11:13] for t in _stamps(s) if t[11:13]}), reverse=True)
    return [r for r in rows if r.get("source") == ordered[0]], True


def hrv_algorithm_of(metric: str, stored: str | None) -> str | None:
    """The algorithm an observation counts as: its stored one (NULL read as 'unknown') for hrv_ms, None for
    every other metric."""
    if metric != HRV_METRIC:
        return None
    return stored if stored in HRV_ALGORITHMS else "unknown"


def hrv_statistic_group(row: dict[str, Any]) -> str:
    """Python twin of db/aggregation.statistic_group_sql for one hrv_ms row: the known algorithm, or 'unknown|'
    plus the importer and source field an unknown value came from, so unknown values from different fields are
    never treated as the same statistic."""
    algorithm = row.get("hrv_algorithm")
    if algorithm in KNOWN_HRV_ALGORITHMS:
        return str(algorithm)
    return f"unknown|{row.get('importer') or ''}|{row.get('source_field') or ''}"


def _resolve_statistic_groups(rows: list[dict[str, Any]], priority: list[str] | None) -> list[dict[str, Any]]:
    """One day's hrv_ms rows reduced to the single (source, statistic group) the projection would aggregate,
    in the projection's own order (db/aggregation._winner_order_by): ranked source first, then most distinct
    hours, then latest observation, then source name (a missing source last), then the group. Rows of one
    algorithm are never kept alongside rows of another."""
    groups: dict[tuple[str | None, str], list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault((row.get("source"), hrv_statistic_group(row)), []).append(row)
    if len(groups) <= 1:
        return rows

    def stamps(key: tuple[str | None, str]) -> list[str]:
        return [str(r.get("timestamp") or "") for r in groups[key]]

    def rank(key: tuple[str | None, str]) -> int | None:
        return priority.index(key[0]) if priority and key[0] in priority else None

    ordered = sorted(groups, key=lambda k: k[1])
    ordered.sort(key=lambda k: (k[0] is None, k[0] or ""))
    ordered.sort(key=lambda k: max(stamps(k)), reverse=True)
    ordered.sort(key=lambda k: len({t[11:13] for t in stamps(k) if t[11:13]}), reverse=True)
    ordered.sort(key=lambda k: (rank(k) is None, rank(k) or 0))
    return groups[ordered[0]]


def aggregate_measurements_to_daily(
    conn: sqlite3.Connection, day: str, source_priority: list[str] | None = None
) -> dict[str, Any]:
    """Roll up one day's measurements into a daily_metrics-shaped preview
    dict (date + whichever metrics have measurements that day), reading
    each metric's aggregation method from the aggregation_rules table —
    the same canonical table db/aggregation.py's trigger-generated SQL
    reads, rather than a separately hand-copied Python dict, so there is
    exactly one place a metric's method is declared. Metrics with no rows
    for `day`, or no aggregation_rules entry, are omitted rather than
    written as null.

    Purely a read-only computation: it does NOT write daily_metrics
    itself (unlike before the measurements/daily_metrics invariant work —
    see db/schema.sql, db/invariant.py). daily_metrics is now a
    trigger-maintained projection that keeps one source's observations per
    (date, metric), chosen from the stored source_priority table (see
    db/aggregation.py), computed the moment a row is inserted/updated/
    deleted. This is a preview of what a *different* source_priority would
    produce, for comparison against daily_metrics' stored value — see
    server.py's aggregate_measurements tool, which surfaces both side by
    side. Given no source_priority it reproduces the stored value.

    When a metric has measurements from more than one source that day,
    resolve_source_conflicts picks which to keep for this preview (using
    source_priority if given, else the stored one) rather than blending
    readings from different devices into one number. See get_metric_provenance to
    inspect a disagreement before deciding on a priority.
    """
    methods = dict(conn.execute("SELECT metric, method FROM aggregation_rules").fetchall())

    cursor = conn.cursor()
    cursor.row_factory = row_class()
    rows = [
        dict(r)
        for r in cursor.execute(
            "SELECT metric, value, timestamp, source, imported_at, created_at, importer, hrv_algorithm, source_field "
            "FROM measurements WHERE timestamp >= :start AND timestamp < :end",
            {"start": day, "end": day + "T24:00:00"},
        ).fetchall()
    ]
    by_metric: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_metric.setdefault(row["metric"], []).append(row)

    stored_priority = db_invariant.get_source_priority(conn)
    result: dict[str, Any] = {"date": day}
    for metric, metric_rows in by_metric.items():
        how = methods.get(metric)
        if how is None:
            continue
        priority = source_priority or stored_priority.get(metric) or stored_priority.get("*")
        if metric == HRV_METRIC:
            kept_rows = _resolve_statistic_groups(metric_rows, priority)
        else:
            kept_rows, _conflict = resolve_source_conflicts(metric_rows, priority)
        values = [(r["value"], r["timestamp"]) for r in kept_rows]
        if how == "sum":
            result[metric] = sum(v for v, _ts in values)
        elif how == "mean":
            result[metric] = round(sum(v for v, _ts in values) / len(values), 1)
        elif how == "last":
            result[metric] = max(values, key=lambda pair: pair[1])[0]
    return result


def count_source_conflicts(conn: sqlite3.Connection, metric: str, start: date, end: date) -> int:
    """Count how many distinct days in [start, end] had a genuine
    multi-source conflict for `metric` -- i.e. days where
    resolve_source_conflicts had to pick a winner between 2+ distinct
    sources, not just multiple readings from the same source.

    Used by server.py's explain_metric_change to flag that a trend or
    baseline computed over this window is partly built on days where
    sources disagreed, without re-deriving that signal from raw
    measurements itself. Does not decide which reading is "right" -- this
    is purely a count of disagreement, for the caller to decide how to
    caveat downstream analytics.
    """
    # limit=-1 (SQLite: no limit): this count is a mandatory caveat, so it must see every row in the window.
    # A MAX_ROWS_RETURNED cap would drop the oldest days (newest-first order) and undercount conflicts.
    # A plain-date end takes in the whole last day, as the projection's date(timestamp) does. An end of
    # "...T23:59:59" dropped a reading in that last second that has fractional seconds, which the timestamp
    # contract allows (.mmm, .ffffff), so a conflict on the window's last day could go uncounted.
    rows = query_measurements(conn, metric=metric, start=start.isoformat(), end=end.isoformat(), limit=-1)
    by_day: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_day.setdefault(row["timestamp"][:10], []).append(row)

    conflicting_days = 0
    for day_rows in by_day.values():
        _kept, conflict = resolve_source_conflicts(day_rows)
        if conflict:
            conflicting_days += 1
    return conflicting_days


# Metrics whose observations carry a measurement algorithm, so a series of them is only meaningful when every
# value is the same statistic. hrv_ms is the only one.
STATISTIC_METRICS = frozenset({HRV_METRIC})


def hrv_compatibility_key(algorithm: str, importer: str | None, source: str | None, field: str | None) -> tuple:
    """Two observations can enter one analytical series only when these keys are equal. A known algorithm is
    compatible with itself across sources (the same statistic); 'unknown' is compatible only with unknown values
    of the same provenance (importer, source and source field), since two unknowns may be different statistics."""
    if algorithm in KNOWN_HRV_ALGORITHMS:
        return (algorithm,)
    return ("unknown", importer, source, field)


def statistic_compatibility(
    conn: sqlite3.Connection, metric: str, windows: Sequence[tuple[date, date]]
) -> dict[str, Any] | None:
    """Whether every observation of `metric` inside the windows (inclusive day ranges, taken together) is the
    same statistic, read from the raw measurements -- not only the ones the projection kept -- so a value that
    lost a source resolution still counts. None for a metric without algorithm semantics (all but hrv_ms).

    Returns {"metric", "compatible", "hrv_algorithms", "groups"}: compatible is False when the windows hold
    SDNN and RMSSD, a known algorithm and unknown, or unknown values of different provenance (see
    hrv_compatibility_key); hrv_algorithms is the sorted set of algorithms present; each group is one
    (algorithm, source, importer, source_field) with its day count and first/last date. No data is compatible,
    with no groups. Read-only."""
    if metric not in STATISTIC_METRICS or not windows:
        return None
    where = " OR ".join("date(timestamp) BETWEEN ? AND ?" for _ in windows)
    params: list[Any] = [metric]
    for start, end in windows:
        params += [start.isoformat(), end.isoformat()]
    rows = conn.execute(
        "SELECT COALESCE(hrv_algorithm, 'unknown') AS algorithm, source, importer, source_field, "
        "COUNT(DISTINCT date(timestamp)), MIN(date(timestamp)), MAX(date(timestamp)) "
        f"FROM measurements WHERE metric = ? AND ({where}) "
        "GROUP BY algorithm, source, importer, source_field",
        params,
    ).fetchall()
    groups = sorted(
        (
            {
                "hrv_algorithm": algorithm if algorithm in HRV_ALGORITHMS else "unknown",
                "source": source,
                "importer": importer,
                "source_field": field,
                "days": days,
                "first_date": first,
                "last_date": last,
            }
            for algorithm, source, importer, field, days, first, last in rows
        ),
        key=lambda g: (g["hrv_algorithm"], g["source"] or "", g["importer"] or "", g["source_field"] or ""),
    )
    keys = {hrv_compatibility_key(g["hrv_algorithm"], g["importer"], g["source"], g["source_field"]) for g in groups}
    return {
        "metric": metric,
        "compatible": len(keys) <= 1,
        "hrv_algorithms": sorted({g["hrv_algorithm"] for g in groups}),
        "groups": groups,
    }


def daily_hrv_algorithms(conn: sqlite3.Connection, start: date, end: date) -> dict[str, str]:
    """{date: algorithm} of each projected hrv_ms day in [start, end] (see daily_metrics.hrv_algorithm)."""
    return {
        day: algorithm or "unknown"
        for day, algorithm in conn.execute(
            "SELECT date, hrv_algorithm FROM daily_metrics WHERE metric = ? AND date >= ? AND date <= ?",
            (HRV_METRIC, start.isoformat(), end.isoformat()),
        )
    }


def device_day_attribution(
    conn: sqlite3.Connection, metric: str, start: date, end: date, device_model: str
) -> dict[str, Any]:
    """Which projected days of `metric` in [start, end] are explicitly attributable to `device_model`. Read-only.

    A day is eligible only when every observation behind its daily_metrics value (the resolved source and, for
    hrv_ms, statistic) states exactly that model, so the value is the projection's own: nothing is re-aggregated
    and source priority is never overridden. A day resting on any unknown-device observation, or on another
    model, is excluded whole, since splitting it would mean a partial sum or a different average.
    `not_selected_days` counts excluded days where the model has observations that the projection did not use."""
    window = (metric, start.isoformat(), end.isoformat())
    used: dict[str, list[tuple[str | None, int]]] = {}
    for day, model, count in conn.execute(
        "SELECT d.date, m.device_model, COUNT(*) FROM daily_metrics d CROSS JOIN measurements m "
        "ON m.metric = d.metric AND date(m.timestamp) = d.date AND m.source IS d.resolved_source "
        "AND (d.hrv_algorithm IS NULL OR d.hrv_algorithm = 'unknown' OR m.hrv_algorithm = d.hrv_algorithm) "
        "WHERE d.metric = ? AND d.date >= ? AND d.date <= ? GROUP BY d.date, m.device_model",
        window,
    ):
        used.setdefault(day, []).append((model, count))
    eligible = {day: rows[0][1] for day, rows in used.items() if [m for m, _ in rows] == [device_model]}
    unknown = {day for day, rows in used.items() if any(m is None for m, _ in rows)}
    observed = {
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT date(timestamp) FROM measurements "
            "WHERE metric = ? AND date(timestamp) >= ? AND date(timestamp) <= ? AND device_model = ?",
            (*window, device_model),
        )
    }
    return {
        "eligible_days": set(eligible),
        "eligible_observations": sum(eligible.values()),
        "excluded_unknown_device_days": len(unknown),
        "excluded_other_device_days": len(used) - len(eligible) - len(unknown),
        "not_selected_days": len(observed - set(eligible)),
    }


def projected_source_summary(
    conn: sqlite3.Connection, metric: str, start: date, end: date, days: set[str] | None = None
) -> dict[str, Any]:
    """Which sources the daily_metrics projection used for `metric` over [start, end], read from the
    projection itself: `sources` is the sorted distinct resolved_source (None shown as "(unattributed)"),
    and `unranked_conflict_days` counts days where several sources had data and none was ranked in
    source_priority, so the winner was an arbitrary tie-break ('fallback'). A day settled by an explicit
    source_priority entry is a documented rule and is not counted.

    When any observation behind those values states a device model, the summary also has `device_models` (the
    sorted distinct known models) and `unknown_device_days` (days resting at least partly on an observation
    with no stated model). Only the resolved source's observations are read. Read-only."""
    rows = [
        row[1:]
        for row in conn.execute(
            "SELECT date, resolved_source, resolution FROM daily_metrics WHERE metric = ? AND date >= ? AND date <= ?",
            (metric, start.isoformat(), end.isoformat()),
        )
        if days is None or row[0] in days
    ]
    sources = sorted({row[0] if row[0] is not None else "(unattributed)" for row in rows})
    summary: dict[str, Any] = {
        "sources": sources,
        "unranked_conflict_days": sum(1 for row in rows if row[1] == "fallback"),
    }
    # CROSS JOIN keeps daily_metrics as the outer loop, so each day is one index seek into measurements.
    device_rows = conn.execute(
        "SELECT DISTINCT d.date, m.device_model FROM daily_metrics d CROSS JOIN measurements m "
        "ON m.metric = d.metric AND date(m.timestamp) = d.date AND m.source IS d.resolved_source "
        "WHERE d.metric = ? AND d.date >= ? AND d.date <= ?",
        (metric, start.isoformat(), end.isoformat()),
    ).fetchall()
    if days is not None:
        device_rows = [row for row in device_rows if row[0] in days]
    models = sorted({model for _day, model in device_rows if model is not None})
    if models:
        summary["device_models"] = models
        summary["unknown_device_days"] = len({day for day, model in device_rows if model is None})
    return summary


# Sanity bounds for each metric: (min, max, human label used in error messages).
# Deliberately generous — meant to catch obvious mistakes (unit confusion,
# a slipped decimal point, a fat-fingered extra digit) rather than to police
# what's "normal". mood is fixed at 1-10 so the scale is consistent across
# every log_daily_metric call, rather than left to whatever scale a given
# session happens to use.
# Derived from metric_registry.METRICS, where each metric's range and
# label are now declared; still exported under this name because
# server.py, sample_data and the tests import it from here.
METRIC_BOUNDS = metric_bounds()


def validate_metrics(metrics: dict[str, Any]) -> None:
    """Raise ValueError if any value in `metrics` (column name -> value,
    typically from a partial log_daily_metric call or a parsed CSV row)
    falls outside METRIC_BOUNDS. None values and unrecognized keys are
    ignored, so this is safe to call on any subset of columns.
    """
    for name, value in metrics.items():
        if value is None or name not in METRIC_BOUNDS:
            continue
        low, high, label = METRIC_BOUNDS[name]
        if not (low <= value <= high):
            raise ValueError(f"{label} must be between {low} and {high}, got {value}")


MAX_NOTES_LENGTH = 2000
MAX_WORKOUT_MINUTES = 1440  # a day; the same ceiling the daily workout_minutes metric has
_BIDI_CONTROLS = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def validate_text_field(
    value: str | None, name: str, *, max_length: int = MAX_TEXT_LENGTH, allow_newlines: bool = False
) -> None:
    """Raise ValueError if free text a client supplies (a source, unit, activity type, notes) is longer than
    max_length or holds control characters. It is stored and later returned to a model verbatim, so it must not be
    able to carry terminal escapes, NUL bytes, bidirectional overrides or megabytes of text. None is accepted.
    Newlines and tabs are allowed only with allow_newlines (notes)."""
    if value is None:
        return
    if len(value) > max_length:
        raise ValueError(f"{name} is longer than {max_length} characters")
    for ch in value:
        if ch in _BIDI_CONTROLS or (unicodedata.category(ch) == "Cc" and not (allow_newlines and ch in "\n\t")):
            raise ValueError(f"{name} contains a control character (U+{ord(ch):04X})")


def validate_start_time(value: str | None) -> None:
    """Raise ValueError unless a workout start_time is HH:MM, HH:MM:SS or an ISO 8601 timestamp (None is fine)."""
    if value is None:
        return
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            datetime.strptime(value, fmt)
            return
        except ValueError:
            continue
    try:
        datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"start_time must be HH:MM or an ISO 8601 timestamp, got {value!r}") from exc


def parse_date(value: str, field_name: str) -> date:
    """Parse a YYYY-MM-DD string, raising a clear, client-facing ValueError otherwise."""
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"{field_name} must be formatted YYYY-MM-DD, got {value!r}") from exc


def resolve_range(start_date: str | None, end_date: str | None, default_days: int) -> tuple[date, date]:
    """Fill in sensible defaults for an open-ended date range and validate it."""
    end = parse_date(end_date, "end_date") if end_date else date.today()
    start = parse_date(start_date, "start_date") if start_date else end - timedelta(days=default_days)
    if start > end:
        raise ValueError(f"start_date ({start}) is after end_date ({end})")
    span = (end - start).days
    if span > MAX_RANGE_DAYS:
        raise ValueError(
            f"Requested range is {span} days, which is over the {MAX_RANGE_DAYS}-day limit. "
            "Narrow start_date/end_date and try again."
        )
    return start, end


MAX_READ_ROWS = 1000  # ceiling on `limit` for the raw-row read tools; keeps one reply a sane size


def validate_read_window(
    start: str | None, end: str | None, limit: int, *, allow_timestamps: bool = False
) -> tuple[str | None, str | None]:
    """Validate the optional bounds and row limit of a raw-row read, raising a client-facing ValueError.

    A bound that is not a real YYYY-MM-DD date (or, with allow_timestamps, an ISO timestamp), a window that ends
    before it starts, or a limit outside 1..MAX_READ_ROWS used to be accepted and silently produce an empty or
    unbounded result, which a caller reads as "no data". An empty string means "not given", as in resolve_range.
    Returns (start, end) with empty strings turned into None.
    """
    if not 1 <= limit <= MAX_READ_ROWS:
        raise ValueError(f"limit must be between 1 and {MAX_READ_ROWS}, got {limit}")
    days: dict[str, str] = {}
    bounds: list[str | None] = []
    for name, value in (("start_date", start), ("end_date", end)):
        value = value or None
        bounds.append(value)
        if value is None:
            continue
        head = value[:10] if allow_timestamps else value
        if parse_date(head, name).isoformat() != head:  # strptime accepts '2026-3-5'; string comparison would not
            raise ValueError(f"{name} must be formatted YYYY-MM-DD, got {value!r}")
        if allow_timestamps and len(value) > 10:
            try:
                datetime.fromisoformat(value)
            except ValueError as exc:
                raise ValueError(f"{name} must be YYYY-MM-DD or an ISO timestamp, got {value!r}") from exc
        days[name] = head
    if "start_date" in days and "end_date" in days and days["start_date"] > days["end_date"]:
        raise ValueError(f"start_date ({days['start_date']}) is after end_date ({days['end_date']})")
    return bounds[0], bounds[1]


def numeric_stats(rows: list[dict[str, Any]], key: str) -> dict[str, float | None]:
    values = [r[key] for r in rows if r.get(key) is not None]
    if not values:
        return {"avg": None, "min": None, "max": None}
    return {"avg": round(sum(values) / len(values), 1), "min": min(values), "max": max(values)}
