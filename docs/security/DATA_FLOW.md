# Data Flow

Internal engineering document, written from the implementation (file and function
names are given for every claim). It traces one health record from a source file
to an AI client and says, at each boundary, what data crosses it, what processes
it, whether it can leave the machine, which controls exist and what risk remains.
It deliberately draws no picture: the controls listed are the only ones found,
and a diagram would suggest layers that do not exist. See
[`THREAT_MODEL.md`](THREAT_MODEL.md) for the threats and
[`SECURITY_READINESS.md`](SECURITY_READINESS.md) for the finding IDs.

The path is: **source → adapter → validation → SQLite → analytics → ClaimEvidence → MCP tool → AI client**.

## Local inference versus cloud inference

This project's code makes **no model call** and, in its own code, **no network
call**. (Only manual evaluation scripts under `eval/` and live-API tests in
`tests/test_tool_routing.py` call a model API; neither ships in the wheel. The
FastMCP framework may check PyPI for a newer FastMCP version at start-up;
`FASTMCP_CHECK_FOR_UPDATES=off` disables it.)

What decides whether health data leaves the machine is the **AI client** the
owner connects:

| Client's model | Where tool results go |
| --- | --- |
| Local model (LM Studio, Ollama) | stay on the machine, subject to that client's own logging |
| Cloud model (Claude Desktop, Cursor, Windsurf, ...) | sent to the provider as part of the conversation; the provider's retention terms apply |

The server cannot tell which it is. Every tool docstring carries the same warning
(`CLOUD_MODEL_WARNING` in `server.py`, pinned by tests). "Local storage" does not
mean "local inference".

## Boundary 1: source file → import adapter

- **Data:** the user's raw export (Apple Health `export.xml`/zip, Health Connect
  JSON, WHOOP, Oura, Fitbit, Garmin, Google Fit, Health Auto Export, CSV).
- **Processing:** `init_db.py` (`main` → `init_health_db` → `detect_adapter` →
  `ADAPTERS[...]`), `import_adapters.py`.
- **Leaves the machine:** no. But raw exports are often moved through iCloud
  Drive, Dropbox or Syncthing before import (`docs/apple-health-auto-sync.md`),
  which is outside this project.
- **Controls:** files are opened by path given on the command line only (no tool
  takes a path); archives are never extracted to disk; XML entity expansion and
  external entities are rejected by expat; zip members are refused above
  `MAX_ARCHIVE_MEMBER_BYTES` or `MAX_ARCHIVE_RATIO` (`_check_zip_member`);
  malformed XML/JSON fails the run and leaves the database untouched; a failed
  read is recorded in `imports` with a sanitised reason (`_failure_reason`).
- **Remaining risk:** the Apple Health stream has only the ratio check (memory
  grows about 0.6 KB per record, SEC-017); no overall input size limit; the file
  name and SHA-256 are stored and later returned by `get_import_status`.

## Boundary 2: adapter → validation

- **Data:** per-record values, timestamps, units, source names, record ids.
- **Processing:** `ingest.normalize_record` / `normalize_batch`; each adapter's
  own record parsing (non-object records are skipped, not fatal:
  `adapt_health_connect`).
- **Leaves the machine:** no.
- **Controls:** metric allowlist from `metric_registry.py`, numeric bounds
  (`logic.validate_metrics`, NaN/inf rejected), timestamp parsing, text capped at
  `MAX_TEXT_LENGTH` (256) for imported strings, rejected records counted and
  skipped.
- **Remaining risk:** accepted text is stored as given, so it can contain
  instructions aimed at a model (SEC-010); control characters are not stripped on
  the import path (only on MCP write tools); source names are not authenticated.

## Boundary 3: validation → SQLite

- **Data:** canonical measurements into `measurements`; sessions into
  `workout_sessions`; run metadata into `imports`.
- **Processing:** `logic.import_measurements` (compare, purge stale keys, insert),
  `db.invariant.bulk_insert_measurements` (drop triggers, one transaction, reinstall
  triggers, `repair`), triggers that project into `daily_metrics`
  (`db/aggregation.py`).
- **Leaves the machine:** no.
- **Controls:** all SQL values are bound parameters; one transaction for purge and
  insert, rolled back on any `BaseException`; one import at a time per database
  file (`logic._import_lock`); new database files are created `0600`; optional
  SQLCipher encryption (`HEALTH_DB_PASSPHRASE`, `logic._apply_encryption_key`);
  WAL mode with `busy_timeout`; backups use SQLite's online backup API and are
  integrity-checked (`db/backup.py`).
- **Remaining risk:** plaintext by default (SEC-014); private fields are stored
  unredacted; no foreign keys (`PRAGMA foreign_keys` is 0) and no uniqueness
  constraint on `measurements` (SEC-022); the projection can lag after a hard
  kill (SEC-002); schema setup (including dropping and recreating triggers) runs
  on every tool call (SEC-029); existing databases and WAL files keep whatever
  mode they already have; the CSV export and `*.pre-restore-*` copies are
  plaintext even with SQLCipher.

## Boundary 4: SQLite → analytics

- **Data:** daily projected values per metric, source summaries.
- **Processing:** `daily_metrics_wide`, `analytics.py`, `source_coverage.py`,
  `evidence.py`, called from `server.py` (`_read_metrics_series`,
  `_fetch_metric_series`).
- **Leaves the machine:** no.
- **Controls:** a metric must be in the registry and must not be in
  `HEALTH_PRIVATE_FIELDS`, or the call is refused before any database read
  (`_read_metrics_series`); correlation lists and recent-change scans skip
  private metrics; data-status uses `exclude_metrics`.
- **Remaining risk:** the read connection first runs schema setup with writes
  (SEC-029); a statistical relationship between a public and a private metric is
  not evaluated.

## Boundary 5: analytics → ClaimEvidence

- **Data:** statistics plus evidence (coverage, gaps, source changes), claim tier
  and wording limits.
- **Processing:** `qs_evidence` (`assess_*`, `combine_decisions`) wrapped by
  `server._claim_evidence`; `data_health.py`.
- **Leaves the machine:** no.
- **Controls:** deterministic, no model, no I/O; weak or sparse data caps the
  claim tier (`tests/test_claim_enforcement.py`, `tests/test_claim_contract.py`).
- **Remaining risk:** the tier is a heuristic and not clinically validated
  (`docs/limitations.md`); the model may ignore the caveats. `explain_metric_change`
  embeds a workout's `activity_type` into its `narrative_facts` text.

## Boundary 6: ClaimEvidence → MCP tool result

- **Data:** one JSON text block plus identical `structuredContent` per call
  (doubling the payload).
- **Processing:** the 20 tools in `server.py` and `tools/`; private values nulled
  by `privacy._redact_private_fields`, `tools/measurements._redact_measurement`,
  `tools/workouts._redact_private_session`; private rows dropped by
  `read_measurements` when no metric is named.
- **Leaves the machine:** not yet; this is the last point inside the server.
- **Controls:** `mask_error_details=True`; input bounds and text checks on write
  tools; row limits on reads (`MAX_ROWS_RETURNED`, `MAX_READ_ROWS`); redaction
  tested in `tests/test_privacy_boundary.py`.
- **Remaining risk:** metadata about private rows is still visible in places (SEC-006,
  SEC-015, SEC-016, SEC-032); `HEALTH_PRIVATE_FIELDS` fails open on a typo
  (SEC-007); `export_health_data_csv` returns an absolute path and writes a
  plaintext file; stored free text is returned verbatim (SEC-010, SEC-033); there
  is no record of what a client received (SEC-024).

## Boundary 6b: Provider API or phone → live sync (optional)

- **Data:** Oura API v2 JSON (`daily_activity`, `sleep`, `workout`) fetched by `quantified-self-sync sync`, or a
  Health Auto Export payload POSTed to `quantified-self-sync listen`.
- **Processing:** written to a 0600 file in a fresh 0700 temporary directory, parsed by the same adapter a file
  import uses (`oura`, `health-auto-export`), then `init_db.import_adapted`; the file is deleted right after
  parsing. Progress is kept in `sync_state` (provider, stream, cursor, timestamps, status, a sanitised error).
- **Leaves the machine:** the Oura access token, client ID/secret and date-range queries, to Oura over HTTPS.
  Nothing from the database is ever sent.
- **Controls:** credentials in the OS keychain or `QS_*` environment variables, never in `health.db`;
  HTTPS-only transport without redirects; webhook bearer token, body cap and loopback default bind
  (`tests/test_sync_connectors.py`).
- **Remaining risk:** the receiver speaks plain HTTP when bound beyond loopback; the transient payload file is
  plaintext even when SQLCipher is in use; adapter warnings printed to the sync log can quote a rejected value.

## Boundary 7: MCP tool → AI client (transport)

- **Data:** the tool result above, plus tool arguments coming back.
- **Processing:** FastMCP over **stdio** (default) or **HTTP** (`PORT` set or
  `--transport http`); optional `ToolTelemetryMiddleware` (`telemetry.py`) records
  tool name, success, duration and error category only.
- **Leaves the machine:** stdio: no. HTTP: only to whoever can reach the
  socket (loopback by default; a non-loopback `FASTMCP_HOST` logs a warning).
- **Controls:** stdio trusts the launching process; HTTP binds to loopback by
  default and `server.HttpHostOriginGuard` answers 403 to any request whose
  `Host` is not `localhost`, `127.0.0.1`, `::1` or in `HEALTH_HTTP_ALLOWED_HOSTS`,
  or whose `Origin` (if present) is not exactly in `HEALTH_HTTP_ALLOWED_ORIGINS`.
  The 403 is sent before the request reaches MCP, and only the offending header
  is logged (SEC-026; `tests/test_http_transport_exposure.py`).
- **Remaining risk:** HTTP has no authentication. The `Host`/`Origin` check stops
  browser-driven DNS rebinding, not a non-browser client that can reach the port,
  and sessions are not bound to a caller (SEC-019); no per-tool
  permission or confirmation; annotations such as `read_only_hint` are advisory
  and the "read-only" tools do write schema DDL (SEC-028, SEC-029).

## Boundary 8: AI client → model and provider

- **Data:** the conversation, which contains every tool result.
- **Processing:** entirely outside this project.
- **Leaves the machine:** **yes if the model is cloud-hosted**; no for a local model.
- **Controls:** none in this project beyond not returning private values and the
  warning text in the tool descriptions.
- **Remaining risk:** the provider's retention and training terms, the client's
  own logs and any other tools connected to the same model. Stored text that the
  model reads can steer its next tool calls.

## Backups, exports and logs (side flows)

| Flow | Written by | Protection | Leaves the machine |
| --- | --- | --- | --- |
| Backups | `db/backup.py: create_backup` | `0600`, integrity-checked, never overwritten, atomic publish; encrypted if SQLCipher is used | only if the owner moves it |
| Restore | `restore_backup` | validated before use, previous database kept aside as `0600` | no |
| CSV export | `tools/health.py: export_health_data_csv` | `0600`, symlinks refused, private columns blank; always plaintext | only if another tool or sync client picks it up |
| Telemetry | `telemetry.py` (only if `QS_TOOL_TELEMETRY_PATH` is set) | `0600`; holds no arguments or values | no |
| stderr logs | `logging` in `server.py` | contain the database path and sanitised errors | depends on the client that captures stderr |

## What the application cannot protect when the host or account is compromised

An attacker with the owner's rights (malware, another process, a stolen logged-in
session) can read the database, WAL, backups and exports, read the passphrase from
the process environment, call the server directly, change the Python environment
or the database, and read whatever the AI client holds. SQLCipher does not help
against that, and redaction of private fields is not a boundary against it.
Disk-level protection (full-disk encryption) is the owner's responsibility.
Nothing in this document should be read as a defence against a compromised
operating system.
