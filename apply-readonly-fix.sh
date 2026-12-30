#!/usr/bin/env bash
# Run from the root of your quantified-self-mcp checkout: bash apply-readonly-fix.sh
set -euo pipefail

[ "$(git branch --show-current)" = main ] || { echo "Not on main; stopping."; exit 1; }
[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "Uncommitted changes; stopping."; exit 1; }
git pull --ff-only origin main

patch_file="$(mktemp)"
trap 'rm -f "$patch_file"' EXIT

cat > "$patch_file" <<'READONLY_FIX_PATCH'
diff --git a/CHANGELOG.md b/CHANGELOG.md
index 6ac374e..5a4b409 100644
--- a/CHANGELOG.md
+++ b/CHANGELOG.md
@@ -7,6 +7,10 @@ Versions correspond to the [PyPI release history](https://pypi.org/project/quant
 
 ## [Unreleased]
 
+### Security
+
+- Tools that only read now open the database read-only. Schema setup and migrations run once at server start-up, which now fails if the database cannot be initialized.
+
 ## [0.12.1] - 2026-12-23
 
 Security hardening for `quantified-self-sync`, clearer importer validation documentation, and a SQLite-only regression guard.
diff --git a/db/invariant.py b/db/invariant.py
index 583430c..abd2bd2 100644
--- a/db/invariant.py
+++ b/db/invariant.py
@@ -41,15 +41,20 @@ def bootstrap(conn: sqlite3.Connection) -> None:
     logic.py's ensure_schema calls into this rather than duplicating it."""
     conn.executescript(_SCHEMA_PATH.read_text())
     _ensure_statistic_columns(conn)
-    conn.executescript(aggregation.generate_trigger_sql())
-    conn.commit()
+    install_triggers(conn)
 
 
 def install_triggers(conn: sqlite3.Connection) -> None:
     """(Re)install just the write-path triggers, without touching table DDL.
-    Used after a bulk import temporarily drops them (see bulk_insert_measurements)."""
-    conn.executescript(aggregation.generate_trigger_sql())
-    conn.commit()
+    Used after a bulk import temporarily drops them (see bulk_insert_measurements).
+
+    The drop-and-create runs in one transaction, so another connection never sees the triggers missing (and
+    a concurrent install cannot fail with "trigger already exists")."""
+    try:
+        conn.executescript(f"BEGIN IMMEDIATE;\n{aggregation.generate_trigger_sql()}\nCOMMIT;")
+    except BaseException:
+        conn.rollback()
+        raise
 
 
 def drop_triggers(conn: sqlite3.Connection) -> None:
diff --git a/docs/security/DATA_FLOW.md b/docs/security/DATA_FLOW.md
index 682154b..4926007 100644
--- a/docs/security/DATA_FLOW.md
+++ b/docs/security/DATA_FLOW.md
@@ -83,8 +83,8 @@ mean "local inference".
 - **Remaining risk:** plaintext by default (SEC-014); private fields are stored
   unredacted; no foreign keys (`PRAGMA foreign_keys` is 0) and no uniqueness
   constraint on `measurements` (SEC-022); the projection can lag after a hard
-  kill (SEC-002); schema setup (including dropping and recreating triggers) runs
-  on every tool call (SEC-029); existing databases and WAL files keep whatever
+  kill (SEC-002);
+  existing databases and WAL files keep whatever
   mode they already have; the CSV export and `*.pre-restore-*` copies are
   plaintext even with SQLCipher.
 
@@ -167,7 +167,8 @@ mean "local inference".
   browser-driven DNS rebinding, not a non-browser client that can reach the port,
   and sessions are not bound to a caller (SEC-019); no per-tool
   permission or confirmation; annotations such as `read_only_hint` are advisory
-  and the "read-only" tools do write schema DDL (SEC-028, SEC-029).
+  although tools that only read the database open it
+  read-only (SEC-028).
 
 ## Boundary 8: AI client → model and provider
 
diff --git a/docs/security/SECURITY_READINESS.md b/docs/security/SECURITY_READINESS.md
index 1ea2557..fb342b0 100644
--- a/docs/security/SECURITY_READINESS.md
+++ b/docs/security/SECURITY_READINESS.md
@@ -28,7 +28,7 @@ repository; `[O]` marks an organisational responsibility that code cannot supply
 | Authentication and authorization | CC6.1, CC6.2 | Person or entity authentication (§164.312(d)) | **MISSING** (stdio: relies on the OS process boundary; HTTP: none) | `server.main` only warns for non-loopback; live test: unauthenticated HTTP client could read, write, clear and export (MCP audit, SEC-019/026); `server.mcp.auth` is `None` | [T] no authentication on HTTP, no `Host`/`Origin` validation (DNS rebinding), sessions not bound to a caller | Bearer token and `Host`/`Origin` allowlist for HTTP; require `--transport http` explicitly |
 | Encryption | CC6.1, CC6.7: protection of data at rest and in transit | Encryption addressed under §164.312(a)(2)(iv) and transmission security (§164.312(e)) (both "addressable") | **PARTIALLY IMPLEMENTED**: *optional* at rest, absent by default | `logic._apply_encryption_key`, `HEALTH_DB_PASSPHRASE` + `sqlcipher3-binary`; tests in `tests/test_logic.py`; CSV export always plaintext (`export_health_data_csv`); `docs/limitations.md` | [T] default is plaintext; exports and `*.pre-restore-*` copies are plaintext; passphrase lives in the process environment; HTTP has no TLS; [O] full-disk encryption is the owner's | Make the encryption option discoverable in README; consider encrypted exports; document TLS must come from a proxy |
 | Audit logging | CC7.2: monitoring and logging of system activity | Audit controls (§164.312(b)) | **PARTIALLY IMPLEMENTED** | `telemetry.py` records tool name, success, duration, error category, request id only, `0600`, off unless `QS_TOOL_TELEMETRY_PATH` is set; `tests/test_tool_telemetry.py`; `imports` table records each import | [T] no log of what data a client read or changed (SEC-024); no tamper evidence; default off; [O] nobody reviews logs | If audit is required, add an opt-in, content-free access log with argument shape, not values |
-| Data integrity | Processing integrity (PI1.x), CC6.1 | Integrity (§164.312(c)) | **PARTIALLY IMPLEMENTED** | parameterised SQL (`logic.py`, `tools/`); value bounds (`logic.validate_metrics`); one transaction per import with rollback on any exception including interrupts (*working tree*: `db/invariant.py: bulk_insert_measurements`, `tests/test_security_import_hardening.py`); per-database import lock (`logic._import_lock`, test with two processes); v7 migration re-runnable (*working tree*, `tests/test_security_sqlite_hardening.py`); backups integrity-checked (`db/backup.py: _check_database`) | [T] no foreign keys, no uniqueness on `measurements`, no start-up integrity check (SEC-022); projection can lag after a hard kill (SEC-002); schema DDL on every call (SEC-029/030); `--replace` with an empty file deletes the importer's data (SEC-008) | Verify and repair the projection at start-up; run schema setup once; refuse empty `--replace` |
+| Data integrity | Processing integrity (PI1.x), CC6.1 | Integrity (§164.312(c)) | **PARTIALLY IMPLEMENTED** | parameterised SQL (`logic.py`, `tools/`); value bounds (`logic.validate_metrics`); one transaction per import with rollback on any exception including interrupts (*working tree*: `db/invariant.py: bulk_insert_measurements`, `tests/test_security_import_hardening.py`); per-database import lock (`logic._import_lock`, test with two processes); read-only connections for reads (`tests/test_readonly_access.py`); v7 migration re-runnable (*working tree*, `tests/test_security_sqlite_hardening.py`); backups integrity-checked (`db/backup.py: _check_database`) | [T] no foreign keys, no uniqueness on `measurements`, no start-up integrity check (SEC-022); projection can lag after a hard kill (SEC-002); `--replace` with an empty file deletes the importer's data (SEC-008) | Verify and repair the projection at start-up; refuse empty `--replace` |
 | Change management | CC8.1: authorised, tested, approved changes | Evaluation (§164.308(a)(8)) | **PARTIALLY IMPLEMENTED** | `.github/workflows/ci.yml` (ruff, mypy, pytest on 3.10 to 3.13, build, wheel check); repository ruleset on `main` requires a PR and the `test` check, blocks force-push and deletion; PR template with a privacy/security checklist; `CHANGELOG.md` | [O] ruleset requires **0 approving reviews** and admins can always bypass; tags are not protected; no CODEOWNERS | Require review for non-maintainer changes, protect `v*` tags, add CODEOWNERS |
 | Risk assessment | CC3.1 to CC3.4 | Risk analysis (§164.308(a)(1)(ii)(A)), required | **DOCUMENTED ONLY** (informal) | `THREAT_MODEL.md` (this pass); internal audit notes; no scoring methodology, no review schedule | [O] no formal, recurring risk analysis; severities are one person's judgment | Adopt a lightweight risk register reviewed each release |
 | Incident response | CC7.3 to CC7.5 | Security incident procedures (§164.308(a)(6)) | **DOCUMENTED ONLY** | `INCIDENT_RESPONSE.md`, `SECURITY.md` (private reporting enabled, verified via the GitHub API) | [O] no on-call, never exercised, no breach-notification procedure tied to a legal entity; the tool cannot say what data a client received | Run a tabletop exercise; decide the notification owner if used for others' data |
diff --git a/docs/security/THREAT_MODEL.md b/docs/security/THREAT_MODEL.md
index dc83611..7bbffce 100644
--- a/docs/security/THREAT_MODEL.md
+++ b/docs/security/THREAT_MODEL.md
@@ -86,7 +86,7 @@ Status words: **mitigated**, **partly mitigated**, **not mitigated**.
 | Spoofing | Any HTTP client acts as the owner's AI client | Loopback default bind and a warning for non-loopback (`server.main`); exact-match `Host`/`Origin` allowlist, 403 otherwise (`server.HttpHostOriginGuard`, SEC-026) | partly mitigated | No authentication (SEC-019): any non-browser client that can reach the port is accepted; sessions are not bound to a caller |
 | Spoofing | Imported data claims to be from a trusted source (`daily-log`, a device name) | Provenance and priority rules | partly mitigated | Free-text source names are not authenticated (SEC-037) |
 | Tampering | A client or injected model writes, overwrites or clears data | Bounds on values, allowlisted fields, annotations (`destructive_hint`) | partly mitigated | No permission boundary (SEC-028); private metrics are writable and clearable (SEC-031); `clear_metric` deletes every source's rows; annotations are advisory only |
-| Tampering | Interrupted or concurrent import corrupts data | Transactions for writes; `BEGIN IMMEDIATE`; rollback on any `BaseException` and a per-database import lock (fixed in the working tree: SEC-001, SEC-003) | partly mitigated | The projection can still fall behind after a hard kill between commit and repair (SEC-002); trigger DDL runs on every call (SEC-029) |
+| Tampering | Interrupted or concurrent import corrupts data | Transactions for writes; `BEGIN IMMEDIATE`; rollback on any `BaseException` and a per-database import lock (fixed in the working tree: SEC-001, SEC-003) | partly mitigated | The projection can still fall behind after a hard kill between commit and repair (SEC-002) |
 | Tampering | Planted symlink makes export overwrite a file | `O_NOFOLLOW` and symlink checks (fixed in the working tree: SEC-020) | mitigated in the working tree | Not released yet; Windows has no `O_NOFOLLOW` (the pre-check still refuses symlinks) |
 | Repudiation | Nobody can show what a client read or changed | Optional content-free call telemetry (`telemetry.py`) | not mitigated | No record of what data was returned or written (SEC-024) |
 | Information disclosure | Private values returned to a client | Redaction in every read path; analytics refuse private metrics (`tests/test_privacy_boundary.py`) | mitigated for values | Metadata leaks: SEC-006, SEC-015, SEC-016, SEC-032; a misspelt `HEALTH_PRIVATE_FIELDS` disables it (SEC-007) |
@@ -94,7 +94,7 @@ Status words: **mitigated**, **partly mitigated**, **not mitigated**.
 | Information disclosure | Health data sent to a cloud model | Tool docstrings and README say so | documented only | The server cannot tell whether the model is local or cloud |
 | Information disclosure | Error text reveals paths or values | `mask_error_details=True`; sanitised import errors (fixed in the working tree: SEC-021, SEC-038) | mostly mitigated | `export_health_data_csv` returns an absolute path (SEC-039); stderr logs contain the database path |
 | Denial of service | Oversized or hostile import files | Archive member and ratio limits (fixed in the working tree: SEC-009); expat entity protections | partly mitigated | Apple Health XML is streamed and bounded only by the ratio check (SEC-017); no overall file size limit |
-| Denial of service | A client floods tools or stores huge text | Text and numeric bounds on write tools (fixed in the working tree: SEC-034/036), row limits on reads | partly mitigated | No rate limit or row cap; unlimited export files; parallel calls fail intermittently because every call runs trigger DDL (SEC-030) |
+| Denial of service | A client floods tools or stores huge text | Text and numeric bounds on write tools (fixed in the working tree: SEC-034/036), row limits on reads | partly mitigated | No rate limit or row cap; unlimited export files |
 | Elevation of privilege | Prompt injection through imported or stored text makes the model call write or export tools | Free text is length-limited and control characters rejected on write; imports cap text at 256 characters | not mitigated for imports | Strings from imported files and workout fields reach the model unmarked (SEC-010, SEC-033); no confirmation step |
 | Elevation of privilege | Malicious dependency or release runs code as the owner | Dependabot, CodeQL, trusted publishing, cosign-verified publisher binary | partly mitigated | Unpinned actions, no lock file, build and publish in one job (supply-chain findings) |
 
@@ -235,7 +235,7 @@ the controls above hold:
 
 Ordered by value. Each maps to an audit finding.
 
-1. Make the "read-only" tools actually read-only: run schema setup once at start-up and open a read-only connection for reads (SEC-029, SEC-030, SEC-002).
+1. Done (SEC-029, SEC-030): schema setup runs once at start-up and reads use read-only connections. Still open from this item: repair the projection after an interrupted import (SEC-002).
 2. HTTP: add a bearer token, require `--transport http` explicitly instead of inferring it from `PORT` (SEC-019, SEC-027). `Host`/`Origin` validation (SEC-026) is implemented; see S3.
 3. A read-only mode and per-tool allowlist, and a confirmation flow for destructive tools (SEC-028).
 4. Mark all stored free text as untrusted in tool output and drop the activity type from `narrative_facts` or quote it (SEC-010, SEC-033).
@@ -243,3 +243,28 @@ Ordered by value. Each maps to an audit finding.
 6. Hide row ids or filter before numbering so gaps do not reveal hidden rows (SEC-032).
 7. Supply chain: pin actions to commit SHAs, split build and publish jobs, add a protected `release` environment and tag ruleset, add `pip-audit` and dependency review to CI, produce an SBOM and build provenance.
 8. Foreign keys and uniqueness in the schema, a start-up integrity check and a projection `verify` (SEC-022, SEC-002).
+
+## Read and write database access
+
+Resolved, with regression tests in `tests/test_readonly_access.py`:
+
+- SEC-029 (schema and trigger setup on every call). `ensure_schema` runs in the server lifespan. Tools that only
+  read use `logic.readonly_connection` (`mode=ro` and `query_only`, no writable fallback).
+- SEC-030 (parallel calls failing). Reads run no DDL, initialization holds a per-database lock
+  (`<database>.init-lock`), and trigger replacement is one transaction.
+
+Not resolved: SEC-002. A hard kill during an import can leave the projection behind the measurements. A later
+write reinstalls missing triggers but does not rebuild rows. SEC-028 (no per-tool permission) is also unchanged:
+write tools remain available to any connected client.
+
+### Operating notes
+
+| Tools | Database access |
+| --- | --- |
+| `read_health_data`, `read_measurements`, `aggregate_measurements`, `get_metric_provenance`, `read_workout_sessions`, `get_data_status`, `get_import_status`, the analytics tools and `health://day/{date}` | read-only |
+| `export_health_data_csv` | read-only; writes (and may overwrite) a CSV file |
+| `log_measurement`, `log_workout_session` | write (adds rows) |
+| `log_daily_metric`, `clear_metric` | write, destructive |
+
+Restart the server after restoring or deleting the database: reads do not migrate or recreate it. A database the
+server cannot initialize (damaged, or a wrong passphrase) now stops start-up.
diff --git a/logic.py b/logic.py
index 4c289bf..cd40cdb 100644
--- a/logic.py
+++ b/logic.py
@@ -606,7 +606,7 @@ def connect_writable(db_path: Any) -> sqlite3.Connection:
     """Open db_path for writing, with a busy_timeout set so a momentary
     lock from a concurrent writer causes a short wait instead of an
     immediate error. Used by every writer: init_db.py, log_daily_metric,
-    clear_metric, and the migration step in server.py's _ensure_db.
+    clear_metric, and schema initialization at server start-up.
 
     Transparently encrypted via SQLCipher if HEALTH_DB_PASSPHRASE is set
     — see "Database encryption" above this function.
@@ -623,46 +623,68 @@ def connect_writable(db_path: Any) -> sqlite3.Connection:
 def readonly_connection(db_path: Path) -> Iterator[sqlite3.Connection]:
     """Open db_path read-only so the caller cannot write to it.
 
-    Prefers SQLite's URI mode=ro, which enforces this at the driver level.
-    Falls back to a normal connection guarded by PRAGMA query_only if
-    mode=ro fails to open the file — which happens if a previous write left
-    a WAL/journal file pending recovery, something SQLite refuses to do
-    while read-only. The fallback still blocks writes, just via SQL rather
-    than the OS-level open flag. Either way, busy_timeout is set so a read
-    landing at the exact instant a write commits waits briefly rather than
-    failing immediately (WAL mode, enabled in ensure_schema, makes this
-    rare in the first place — readers don't normally block on a writer at
-    all). row_factory is set to row_class() (see there for why this
-    matters when the database is encrypted).
-
-    Moved here from server.py (which now just re-exports this) since none
-    of this is actually MCP-specific — it's the same database-opening
-    decision connect_writable makes, just read-only, and both need to
-    agree on which driver module is in play for a given HEALTH_DB_PASSPHRASE.
+    SQLite's URI mode=ro refuses writes at the file level, and PRAGMA query_only refuses them again at the SQL
+    level. There is no writable fallback: a database that cannot be opened read-only (missing, or holding a hot
+    rollback journal that needs recovery) raises the driver's error. Recovery is a write, so it belongs to
+    initialization (ensure_schema) or a write operation. A WAL database left by a crashed writer opens normally.
+
+    Never creates the file, runs DDL or migrates. row_factory is set to row_class() (see there for why this
+    matters when the database is encrypted), and the connection is closed on every path.
     """
     db_path = Path(db_path)
     module = _db_module()
-    uri = db_path.resolve().as_uri() + "?mode=ro"
+    conn = module.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
     try:
-        conn = module.connect(uri, uri=True)
-        _apply_encryption_key(conn, module, db_path)
-        conn.execute("SELECT 1")  # force the open now, not on the caller's first real query
-    except module.OperationalError:
-        logger.warning(
-            "Could not open %s read-only (likely a pending WAL/journal); falling back to a query_only connection.",
-            db_path,
-        )
-        conn = module.connect(str(db_path))
+        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
         _apply_encryption_key(conn, module, db_path)
         conn.execute("PRAGMA query_only = ON")
-    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
-    conn.row_factory = row_class()
-    try:
+        conn.row_factory = row_class()
         yield conn
     finally:
         conn.close()
 
 
+# How long one process waits for another to finish initializing the schema. Longer than BUSY_TIMEOUT_MS
+# because a migration that rebuilds the projection of a large database can take a while.
+SCHEMA_LOCK_TIMEOUT_S = 120
+
+
+@contextmanager
+def _schema_lock(conn: sqlite3.Connection) -> Iterator[None]:
+    """Let one thread or process at a time initialize a database file: migrations are check-then-ALTER sequences
+    that two concurrent starts could otherwise both run. The lock is an exclusive transaction on the empty
+    side file `<database>.init-lock`, so it works on every platform and is released if the holder dies.
+    An in-memory database has no file and is not locked."""
+    path = next((file for _seq, name, file in conn.execute("PRAGMA database_list") if name == "main" and file), None)
+    if path is None:
+        yield
+        return
+    _create_owner_only(path + ".init-lock")
+    lock = sqlite3.connect(path + ".init-lock", timeout=SCHEMA_LOCK_TIMEOUT_S, isolation_level=None)
+    try:
+        lock.execute("BEGIN EXCLUSIVE")
+        yield
+    finally:
+        lock.close()  # closing rolls back, which releases the lock
+
+
+_PROJECTION_TRIGGERS = frozenset({"trg_measurements_ai", "trg_measurements_au", "trg_measurements_ad"})
+
+
+def ensure_write_ready(conn: sqlite3.Connection) -> None:
+    """For write operations. Initialization belongs to server start-up, so this only checks, and calls
+    ensure_schema when the database is not usable for a write: not yet initialized or older than this release
+    (created or restored after start-up), or missing a projection trigger (a bulk load killed between dropping
+    and reinstalling them). A healthy database is not touched. Reinstalling a missing trigger does not rebuild
+    rows the projection missed meanwhile."""
+    version = conn.execute("PRAGMA user_version").fetchone()[0]
+    if version > SCHEMA_VERSION:
+        return
+    installed = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
+    if version < SCHEMA_VERSION or not _PROJECTION_TRIGGERS <= installed:
+        ensure_schema(conn)
+
+
 def ensure_schema(conn: sqlite3.Connection) -> None:
     """Bring `conn`'s schema up to SCHEMA_VERSION, running whichever
     migrations in MIGRATIONS haven't been applied yet.
@@ -690,6 +712,10 @@ def ensure_schema(conn: sqlite3.Connection) -> None:
     versa — the two only conflict if two writes land at the exact same
     instant, which busy_timeout above then covers.
 
+    One caller at a time per database file (see _schema_lock). This is
+    initialization: the server runs it at start-up, never on a read, and
+    write tools reach it only through ensure_write_ready.
+
     Also (re)installs the measurements -> daily_metrics trigger set on
     every call, via db_invariant.bootstrap() — cheap and idempotent for
     the same reason the rest of this function is (see db/invariant.py),
@@ -697,31 +723,32 @@ def ensure_schema(conn: sqlite3.Connection) -> None:
     first creates the narrow daily_metrics table: bootstrap() is what
     keeps the triggers installed, migrations only touch table DDL.
 
-    Safe and cheap to call on every startup/import — every migration is a
+    Safe to call on every startup/import — every migration is a
     no-op once already applied, and user_version already at SCHEMA_VERSION
     is the common case. Requires a writable connection; commits before
     returning.
     """
-    conn.execute("PRAGMA journal_mode = WAL")
-    current_version = conn.execute("PRAGMA user_version").fetchone()[0]
-    if current_version > SCHEMA_VERSION:
-        logger.warning(
-            "Database schema version %d is newer than this version of quantified-self-mcp expects (%d); "
-            "leaving it as-is. You may need to upgrade quantified-self-mcp.",
-            current_version,
-            SCHEMA_VERSION,
-        )
-        return
-    for version, _description, migrate in MIGRATIONS:
-        if version <= current_version:
-            continue
-        migrate(conn)
-        # Not parameterized: PRAGMA doesn't accept bound parameters, and
-        # `version` is always one of our own MIGRATIONS entries, never
-        # user input.
-        conn.execute(f"PRAGMA user_version = {version}")
-    conn.commit()
-    db_invariant.bootstrap(conn)
+    with _schema_lock(conn):
+        conn.execute("PRAGMA journal_mode = WAL")
+        current_version = conn.execute("PRAGMA user_version").fetchone()[0]
+        if current_version > SCHEMA_VERSION:
+            logger.warning(
+                "Database schema version %d is newer than this version of quantified-self-mcp expects (%d); "
+                "leaving it as-is. You may need to upgrade quantified-self-mcp.",
+                current_version,
+                SCHEMA_VERSION,
+            )
+            return
+        for version, _description, migrate in MIGRATIONS:
+            if version <= current_version:
+                continue
+            migrate(conn)
+            # Not parameterized: PRAGMA doesn't accept bound parameters, and
+            # `version` is always one of our own MIGRATIONS entries, never
+            # user input.
+            conn.execute(f"PRAGMA user_version = {version}")
+        conn.commit()
+        db_invariant.bootstrap(conn)
 
 
 # Sentinel `measurements.source` value for a row written by
diff --git a/server.py b/server.py
index f38dcbc..0575741 100644
--- a/server.py
+++ b/server.py
@@ -54,8 +54,8 @@ import os
 import re
 import sqlite3
 import sys
-from collections.abc import Iterator, Sequence
-from contextlib import contextmanager
+from collections.abc import AsyncIterator, Iterator, Sequence
+from contextlib import asynccontextmanager, contextmanager
 from datetime import date as date_type
 from datetime import timedelta
 from pathlib import Path
@@ -109,7 +109,6 @@ from logic import (
     projected_source_summary,
     query_workout_sessions,
     resolve_range,
-    row_class,
     statistic_compatibility,
 )
 from logic import (
@@ -258,7 +257,20 @@ TOOL_ROUTING_INSTRUCTIONS = (
     "- which imports ran, and whether the last one failed -> get_import_status\n"
 )
 
-mcp = FastMCP("Quantified Self", instructions=TOOL_ROUTING_INSTRUCTIONS, mask_error_details=True)
+
+@asynccontextmanager
+async def _lifespan(_server: FastMCP) -> AsyncIterator[None]:
+    """Create or migrate the database before any request is accepted. A failure propagates, so the server does
+    not start on a database it could not initialize."""
+    try:
+        _ensure_db(HEALTH_DB_PATH)
+    except Exception:
+        logger.exception("Could not initialize the database at %s; the server will not start.", HEALTH_DB_PATH)
+        raise
+    yield
+
+
+mcp = FastMCP("Quantified Self", instructions=TOOL_ROUTING_INSTRUCTIONS, mask_error_details=True, lifespan=_lifespan)
 
 # One central, privacy-safe record of every tool call (name, success, duration, error category; never arguments,
 # results or messages). In memory only unless QS_TOOL_TELEMETRY_PATH is set. See telemetry.py.
@@ -470,7 +482,8 @@ app = mcp.http_app(middleware=[Middleware(HttpHostOriginGuard)], host_origin_pro
 
 
 def _ensure_db(db_path: Path) -> None:
-    """Create the database if it doesn't exist yet, and migrate it to the
+    """Run once at start-up (see _lifespan), never from a tool: create the
+    database if it doesn't exist yet, and migrate it to the
     current schema either way (adds any columns introduced since the file
     was first created — see logic.ensure_schema).
 
@@ -494,14 +507,8 @@ def _ensure_db(db_path: Path) -> None:
 
 @contextmanager
 def _readonly_connection(db_path: Path) -> Iterator[sqlite3.Connection]:
-    """Ensure db_path exists (creating an empty, migrated database if this
-    is a first run — see _ensure_db), then open it read-only. The actual
-    read-only-opening logic (including optional SQLCipher decryption) now
-    lives in logic.readonly_connection, since none of it is MCP-specific;
-    this wrapper just adds the create-on-first-run behavior server.py
-    itself needs.
-    """
-    _ensure_db(db_path)
+    """logic.readonly_connection, under the name this module's readers use. It never creates, migrates or
+    repairs the database; start-up does that (see _lifespan)."""
     with _logic_readonly_connection(db_path) as conn:
         yield conn
 
@@ -552,9 +559,8 @@ def _fetch_metrics_series(
     values in the window are not all one statistic (see _read_metrics_series).
 
     _fetch_metric_series is this for a single metric. A tool that needs many
-    series (get_recent_changes reads every metric) should call this once:
-    _ensure_db re-runs the schema/trigger bootstrap on every connection, and
-    that, not the query, was most of such a tool's time.
+    series (get_recent_changes reads every metric) should call this once, so
+    it opens one connection and runs one query.
 
     Every Layer-2/Layer-3 tool below goes through this, so each gets the
     same two guardrails read_health_data already applies: an unrecognized
@@ -797,10 +803,8 @@ def _migrated_claim_fields_comparative(assessment: Assessment, evidence_a: Evide
 #     (a replaced value or file counts, not only a deleted row).
 #   - idempotent_hint: True if repeating the same call leaves the same state.
 #   - open_world_hint: always False; everything is local SQLite + local disk.
-# Read-only tools may still trigger _ensure_db / ensure_schema first (creating
-# an empty database on first run, applying pending migrations, reinstalling
-# triggers). That is idempotent schema housekeeping that never changes
-# recorded health data, so it does not make a read tool non-read-only.
+# Tools that only read the database use _readonly_connection, which cannot
+# write. Creating and migrating it happens at start-up (_lifespan).
 
 
 read_health_data, export_health_data_csv, log_daily_metric, clear_metric = register_health_tools(
@@ -1698,13 +1702,8 @@ def explain_metric_change(metric: str, date: str) -> ExplainMetricChangeResult:
     sessions: list[WorkoutSessionRow] = []
     if metric == "workout_minutes":
         try:
-            conn = connect_writable(HEALTH_DB_PATH)
-            try:
-                ensure_schema(conn)
-                conn.row_factory = row_class()
+            with _readonly_connection(HEALTH_DB_PATH) as conn:
                 session_rows = query_workout_sessions(conn, start=date, end=date)
-            finally:
-                conn.close()
         except db_error_types() as exc:
             logger.error("Database error reading from %s: %s", HEALTH_DB_PATH, exc)
         else:
diff --git a/tests/test_measurement_tools.py b/tests/test_measurement_tools.py
index b1f006c..d7cf27e 100644
--- a/tests/test_measurement_tools.py
+++ b/tests/test_measurement_tools.py
@@ -32,6 +32,7 @@ def _fresh_server(tmp_path, monkeypatch, private_fields=""):
         sys.modules.pop(name, None)
     import server
 
+    server._ensure_db(server.HEALTH_DB_PATH)  # what the server lifespan does at start-up
     return server
 
 
@@ -218,14 +219,10 @@ def test_read_measurements_limit_keeps_the_most_recent_rows(seeded):
     assert result.count == 2
 
 
-def test_read_measurements_read_failure_reports_database_error(srv, monkeypatch):
-    import tools.measurements as tm
-
-    def _broken(*a, **k):
-        raise sqlite3.OperationalError("disk I/O error")
-
-    _, read_measurements, *_rest, log = _tools_with(srv)
-    monkeypatch.setattr(tm, "connect_writable", _broken)
+def test_read_measurements_read_failure_reports_database_error(srv):
+    _, read_measurements, *_rest, log = _tools_with(
+        srv, readonly_connection=lambda p: _failing_readonly("disk I/O error")
+    )
     with pytest.raises(ToolError, match=r"\[database_error\]"):
         read_measurements()
     assert log.errors
@@ -296,14 +293,8 @@ def test_provenance_no_data_returns_empty_sources(srv):
     assert result.conflict is False
 
 
-def test_provenance_read_failure_reports_database_error(srv, monkeypatch):
-    import tools.measurements as tm
-
-    def _broken(*a, **k):
-        raise sqlite3.OperationalError("disk I/O error")
-
-    *_, get_metric_provenance, log = _tools_with(srv)
-    monkeypatch.setattr(tm, "connect_writable", _broken)
+def test_provenance_read_failure_reports_database_error(srv):
+    *_, get_metric_provenance, log = _tools_with(srv, readonly_connection=lambda p: _failing_readonly("disk I/O error"))
     with pytest.raises(ToolError, match=r"\[database_error\]"):
         get_metric_provenance(metric="steps", date="2026-01-10")
     assert log.errors
diff --git a/tests/test_readonly_access.py b/tests/test_readonly_access.py
new file mode 100644
index 0000000..6515bd3
--- /dev/null
+++ b/tests/test_readonly_access.py
@@ -0,0 +1,227 @@
+"""Schema setup happens at server start-up, and read tools cannot write (SEC-029, SEC-030).
+
+Everything runs on throwaway databases under tmp_path, against real SQLite behaviour.
+"""
+
+from __future__ import annotations
+
+import asyncio
+import sqlite3
+import sys
+from concurrent.futures import ThreadPoolExecutor
+from contextlib import closing
+from pathlib import Path
+
+import pytest
+from fastmcp import Client
+
+sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
+
+import logic  # noqa: E402
+
+READ_TOOLS = {
+    "read_health_data": {},
+    "read_measurements": {"metric": "steps"},
+    "aggregate_measurements": {"date": "2026-01-10"},
+    "get_metric_provenance": {"metric": "steps", "date": "2026-01-10"},
+    "read_workout_sessions": {},
+    "get_data_status": {},
+    "get_import_status": {},
+    "get_metric_history": {"metric": "steps"},
+    "get_baseline": {"metric": "steps"},
+    "calculate_metric_trend": {"metric": "steps"},
+    "detect_metric_anomalies": {"metric": "steps"},
+    "find_metric_correlation": {"metric_a": "steps", "metric_b": "mood"},
+    "compare_metric_periods": {
+        "metric": "steps",
+        "period_a_start": "2026-01-01",
+        "period_a_end": "2026-01-05",
+        "period_b_start": "2026-01-06",
+        "period_b_end": "2026-01-10",
+    },
+    "get_recent_changes": {},
+    "explain_metric_change": {"metric": "workout_minutes", "date": "2026-01-10"},
+}
+# export_health_data_csv writes a file, not the database, so it is here rather than in READ_TOOLS.
+OTHER_TOOLS = {"export_health_data_csv", "log_daily_metric", "clear_metric", "log_measurement", "log_workout_session"}
+
+
+@pytest.fixture
+def server(tmp_path, monkeypatch):
+    monkeypatch.setenv("HEALTH_DB_PATH", str(tmp_path / "health.db"))
+    monkeypatch.delenv("HEALTH_DB_PASSPHRASE", raising=False)
+    monkeypatch.setenv("HEALTH_PRIVATE_FIELDS", "")
+    for name in ("server", "privacy", "tools.health", "tools.measurements", "tools.workouts"):
+        sys.modules.pop(name, None)
+    import server
+
+    return server
+
+
+def _make_db(path: Path) -> Path:
+    with closing(logic.connect_writable(path)) as conn:
+        logic.ensure_schema(conn)
+        conn.execute("INSERT INTO measurements (timestamp, metric, value) VALUES ('2026-01-10T08:00:00','steps',5)")
+        conn.commit()
+    return path
+
+
+def _steps(path: Path) -> list[float]:
+    with logic.readonly_connection(path) as conn:
+        return [row[0] for row in conn.execute("SELECT value FROM daily_metrics WHERE metric = 'steps'")]
+
+
+async def test_startup_initializes_the_schema(server):
+    assert not server.HEALTH_DB_PATH.exists()
+    async with Client(server.mcp):
+        with logic.readonly_connection(server.HEALTH_DB_PATH) as conn:
+            assert conn.execute("PRAGMA user_version").fetchone()[0] == logic.SCHEMA_VERSION
+
+
+async def test_startup_fails_on_a_database_it_cannot_initialize(server):
+    server.HEALTH_DB_PATH.write_bytes(b"not a database" * 100)
+    with pytest.raises(Exception, match="not a database"):
+        async with Client(server.mcp):
+            pass
+
+
+async def test_read_tools_run_no_ddl_and_cannot_write(server, monkeypatch):
+    """SQLite's authorizer sees every action a statement would take, so this records any write or DDL that any
+    read tool attempts, on any connection it opens. Every connection must be read-only."""
+    statements: list[int] = []
+    opened: list[str] = []
+    forbidden = {
+        getattr(sqlite3, f"SQLITE_{name}")
+        for name in (
+            "INSERT", "UPDATE", "DELETE", "ALTER_TABLE", "CREATE_TABLE", "CREATE_INDEX", "CREATE_TRIGGER",
+            "DROP_TABLE", "DROP_INDEX", "DROP_TRIGGER",
+        )
+    }  # fmt: skip
+    real_connect = sqlite3.connect
+
+    def spy(database, *args, **kwargs):
+        opened.append(str(database))
+        conn = real_connect(database, *args, **kwargs)
+        conn.set_authorizer(lambda action, *_: (statements.append(action), sqlite3.SQLITE_OK)[1])
+        return conn
+
+    async with Client(server.mcp) as client:
+        assert {t.name for t in await client.list_tools()} == set(READ_TOOLS) | OTHER_TOOLS
+        await client.call_tool("log_measurement", {"timestamp": "2026-01-10", "metric": "steps", "value": 5})
+        monkeypatch.setattr(sqlite3, "connect", spy)
+        for name, args in READ_TOOLS.items():
+            await client.call_tool(name, args)
+        await client.read_resource("health://day/2026-01-10")
+
+    assert opened and all(target.endswith("?mode=ro") for target in opened), opened
+    assert not forbidden & set(statements)
+
+
+@pytest.mark.parametrize(
+    "sql",
+    [
+        "INSERT INTO measurements (timestamp, metric, value) VALUES ('2026-01-11', 'steps', 1)",
+        "UPDATE measurements SET value = 99",
+        "DELETE FROM measurements",
+        "CREATE TABLE sneaky (x)",
+        "CREATE TEMP TABLE sneaky (x)",
+        "CREATE TRIGGER sneaky AFTER INSERT ON measurements BEGIN SELECT 1; END",
+        "DROP TRIGGER trg_measurements_ai",
+    ],
+)
+def test_read_connection_refuses_every_write(tmp_path, sql):
+    db = _make_db(tmp_path / "health.db")
+    with logic.readonly_connection(db) as conn:
+        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
+        with pytest.raises(sqlite3.OperationalError):
+            conn.execute(sql)
+    assert _steps(db) == [5]
+
+
+def test_mode_ro_still_refuses_writes_if_query_only_is_switched_off(tmp_path):
+    db = _make_db(tmp_path / "health.db")
+    with logic.readonly_connection(db) as conn:
+        conn.execute("PRAGMA query_only = OFF")
+        with pytest.raises(sqlite3.OperationalError, match="readonly"):
+            conn.execute("DELETE FROM measurements")
+
+
+def test_read_connection_does_not_create_a_missing_database(tmp_path):
+    with pytest.raises(sqlite3.OperationalError), logic.readonly_connection(tmp_path / "absent.db"):
+        pass
+    assert not list(tmp_path.iterdir())
+
+
+def test_read_connection_is_closed_when_the_caller_raises(tmp_path):
+    db = _make_db(tmp_path / "health.db")
+    with pytest.raises(KeyError), logic.readonly_connection(db) as conn:
+        raise KeyError("boom")
+    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
+        conn.execute("SELECT 1")
+
+
+def test_encrypted_read_connection_reads_and_refuses_writes(tmp_path, monkeypatch):
+    pytest.importorskip("sqlcipher3")
+    monkeypatch.setenv("HEALTH_DB_PASSPHRASE", "correct horse's battery")
+    db = _make_db(tmp_path / "health.db")
+    assert not db.read_bytes().startswith(b"SQLite format 3")
+    assert _steps(db) == [5]
+    with logic.readonly_connection(db) as conn, pytest.raises(logic.db_error_types()):
+        conn.execute("DELETE FROM measurements")
+
+
+def test_concurrent_initialization_of_one_database(tmp_path):
+    db = tmp_path / "health.db"
+
+    def start(_):
+        with closing(logic.connect_writable(db)) as conn:
+            logic.ensure_schema(conn)
+
+    with ThreadPoolExecutor(8) as pool:
+        list(pool.map(start, range(24)))
+    with logic.readonly_connection(db) as conn:
+        assert conn.execute("PRAGMA user_version").fetchone()[0] == logic.SCHEMA_VERSION
+
+
+def test_a_reader_is_not_blocked_by_an_open_write_transaction(tmp_path):
+    db = _make_db(tmp_path / "health.db")
+    with closing(logic.connect_writable(db)) as writer:
+        writer.execute("BEGIN IMMEDIATE")
+        writer.execute("INSERT INTO measurements (timestamp, metric, value) VALUES ('2026-01-10','steps',1)")
+        assert _steps(db) == [5]  # the last committed state, without waiting
+        writer.commit()
+    assert _steps(db) == [6]
+
+
+async def test_parallel_reads_and_writes_all_succeed(server):
+    async with Client(server.mcp) as client:
+        write = {"timestamp": "2026-01-10", "metric": "steps", "value": 1}
+        calls = [client.call_tool("log_measurement", write) for _ in range(10)]
+        calls += [client.call_tool("read_health_data", {}) for _ in range(20)]
+        await asyncio.gather(*calls)
+    assert _steps(server.HEALTH_DB_PATH) == [10]
+
+
+def test_write_check_leaves_a_healthy_database_alone_and_restores_missing_triggers(tmp_path, monkeypatch):
+    db = _make_db(tmp_path / "health.db")
+    calls = []
+    real = logic.ensure_schema
+    monkeypatch.setattr(logic, "ensure_schema", lambda conn: (calls.append(1), real(conn)))
+    with closing(logic.connect_writable(db)) as conn:
+        logic.ensure_write_ready(conn)
+        assert not calls
+        logic.db_invariant.drop_triggers(conn)  # as if a bulk import had been killed here
+        logic.ensure_write_ready(conn)
+        assert calls == [1]
+        conn.execute("INSERT INTO measurements (timestamp, metric, value) VALUES ('2026-01-10','steps',2)")
+        conn.commit()
+    assert _steps(db) == [7]
+
+
+async def test_startup_migrates_an_old_database(server):
+    with closing(sqlite3.connect(server.HEALTH_DB_PATH)) as conn:
+        conn.executescript(logic.HEALTH_SCHEMA)
+        conn.execute("INSERT INTO daily_metrics (date, steps) VALUES ('2026-01-10', 42)")
+        conn.commit()
+    async with Client(server.mcp):
+        assert _steps(server.HEALTH_DB_PATH) == [42]
diff --git a/tests/test_security_mcp_hardening.py b/tests/test_security_mcp_hardening.py
index 5c22f58..80c00c1 100644
--- a/tests/test_security_mcp_hardening.py
+++ b/tests/test_security_mcp_hardening.py
@@ -23,6 +23,7 @@ def srv(tmp_path, monkeypatch):
         sys.modules.pop(name, None)
     import server
 
+    server._ensure_db(server.HEALTH_DB_PATH)  # what the server lifespan does at start-up
     return server
 
 
@@ -136,8 +137,8 @@ def test_find_metric_correlation_rejects_an_absurd_lag(srv, lag):
 
 
 async def test_day_resource_does_not_return_raw_database_error_text(srv, tmp_path):
-    (tmp_path / "health.db").write_bytes(b"NOT A DATABASE " * 500)
     async with Client(srv.mcp) as client:
+        (tmp_path / "health.db").write_bytes(b"NOT A DATABASE " * 500)  # damaged after start-up
         with pytest.raises(Exception) as exc:
             await client.read_resource("health://day/2026-01-01")
     assert "not a database" not in str(exc.value).lower()
diff --git a/tests/test_server.py b/tests/test_server.py
index 1876e2c..3d89d81 100644
--- a/tests/test_server.py
+++ b/tests/test_server.py
@@ -38,6 +38,8 @@ def health_db(tmp_path, monkeypatch):
     sys.modules.pop("tools.workouts", None)
     import server
 
+    server._ensure_db(server.HEALTH_DB_PATH)  # what the server lifespan does at start-up
+
     return server
 
 
diff --git a/tools/health.py b/tools/health.py
index d29f4ea..48441cd 100644
--- a/tools/health.py
+++ b/tools/health.py
@@ -36,7 +36,7 @@ from logic import (
     connect_writable,
     daily_metrics_wide,
     db_error_types,
-    ensure_schema,
+    ensure_write_ready,
     numeric_stats,
     parse_date,
     resolve_range,
@@ -376,7 +376,7 @@ def register_health_tools(
         try:
             conn = connect_writable(db_path)
             try:
-                ensure_schema(conn)
+                ensure_write_ready(conn)
                 upsert_daily_metric_measurements(conn, day.isoformat(), provided)
                 rows = daily_metrics_wide(conn, metric_columns, day.isoformat(), day.isoformat())
                 row = rows[0] if rows else None
@@ -434,7 +434,7 @@ def register_health_tools(
         try:
             conn = connect_writable(db_path)
             try:
-                ensure_schema(conn)
+                ensure_write_ready(conn)
                 deleted = clear_daily_metric(conn, day.isoformat(), field)
                 rows = daily_metrics_wide(conn, metric_columns, day.isoformat(), day.isoformat())
                 row = rows[0] if rows else None
diff --git a/tools/measurements.py b/tools/measurements.py
index 0bb4ec4..5c7a1ec 100644
--- a/tools/measurements.py
+++ b/tools/measurements.py
@@ -36,7 +36,7 @@ from logic import (
     connect_writable,
     daily_metrics_wide,
     db_error_types,
-    ensure_schema,
+    ensure_write_ready,
     insert_measurement,
     parse_date,
     query_measurements,
@@ -238,7 +238,7 @@ def register_measurement_tools(
         try:
             conn = connect_writable(db_path)
             try:
-                ensure_schema(conn)
+                ensure_write_ready(conn)
                 new_id = insert_measurement(conn, timestamp, metric, value, unit, source, source_type)
                 conn.row_factory = row_class()
                 row = conn.execute("SELECT * FROM measurements WHERE id = ?", (new_id,)).fetchone()
@@ -326,17 +326,12 @@ def register_measurement_tools(
         except ValueError as exc:
             raise _tool_error(ERR_INVALID_RANGE, str(exc)) from exc
         try:
-            conn = connect_writable(db_path)
-            try:
-                ensure_schema(conn)
+            with readonly_connection(db_path) as conn:
                 if metric is not None:
                     _require_known_metric(conn, metric)
-                conn.row_factory = row_class()
                 rows = query_measurements(
                     conn, metric=metric, start=start_date, end=end_date, source=source, limit=limit
                 )
-            finally:
-                conn.close()
         except db_error_types() as exc:
             logger.error("Database error reading from %s: %s", db_path, exc)
             raise _tool_error(ERR_DATABASE_ERROR, "Could not read the health database. Try again in a moment.") from exc
@@ -466,13 +461,9 @@ def register_measurement_tools(
             raise _tool_error(ERR_INVALID_DATE, str(exc)) from exc
 
         try:
-            conn = connect_writable(db_path)
-            try:
-                ensure_schema(conn)
+            with readonly_connection(db_path) as conn:
                 _require_known_metric(conn, metric)
                 result = _get_metric_provenance(conn, metric, day.isoformat())
-            finally:
-                conn.close()
         except db_error_types() as exc:
             logger.error("Database error reading from %s: %s", db_path, exc)
             raise _tool_error(ERR_DATABASE_ERROR, "Could not read the health database. Try again in a moment.") from exc
diff --git a/tools/workouts.py b/tools/workouts.py
index 38dc21d..8be84bf 100644
--- a/tools/workouts.py
+++ b/tools/workouts.py
@@ -7,10 +7,8 @@ verbatim. Each tool body is unchanged; only the one server.py
 global/helper each referenced is now a closure-bound parameter of
 register_workout_tools instead of a module-level name: HEALTH_DB_PATH
 -> db_path. logger is passed through under its original name.
-read_workout_sessions uses connect_writable, not a readonly_connection
-helper, despite its read_only_hint=True annotation — pre-existing
-behavior, unchanged by this move. See server.py for the call that
-wires these back in.
+read_workout_sessions reads through readonly_connection. See server.py
+for the call that wires these back in.
 """
 
 from mcp.types import ToolAnnotations
@@ -34,10 +32,11 @@ from logic import (
     WORKOUT_INTENSITIES,
     connect_writable,
     db_error_types,
-    ensure_schema,
+    ensure_write_ready,
     insert_workout_session,
     parse_date,
     query_workout_sessions,
+    readonly_connection,
     row_class,
     validate_metrics,
     validate_read_window,
@@ -172,7 +171,7 @@ def register_workout_tools(
         try:
             conn = connect_writable(db_path)
             try:
-                ensure_schema(conn)
+                ensure_write_ready(conn)
                 new_id = insert_workout_session(
                     conn,
                     date=date,
@@ -241,15 +240,10 @@ def register_workout_tools(
         except ValueError as exc:
             raise _tool_error(ERR_INVALID_RANGE, str(exc)) from exc
         try:
-            conn = connect_writable(db_path)
-            try:
-                ensure_schema(conn)
-                conn.row_factory = row_class()
+            with readonly_connection(db_path) as conn:
                 rows = query_workout_sessions(
                     conn, start=start_date, end=end_date, activity_type=activity_type, limit=limit
                 )
-            finally:
-                conn.close()
         except db_error_types() as exc:
             logger.error("Database error reading from %s: %s", db_path, exc)
             raise _tool_error(ERR_DATABASE_ERROR, "Could not read the health database. Try again in a moment.") from exc
READONLY_FIX_PATCH

git apply --index "$patch_file"
git diff --cached --check
git commit -m "fix: enforce read-only database access"
git push origin main
