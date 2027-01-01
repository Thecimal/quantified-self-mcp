# Changelog

All notable changes to this project are documented here.

Format loosely follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions correspond to the [PyPI release history](https://pypi.org/project/quantified-self-mcp/#history).

## [Unreleased]

**Upgrading (HTTP transport only; stdio is unaffected):** add `--transport http` to your start command and set
`HEALTH_HTTP_BEARER_TOKEN` (32+ characters), then configure clients to send `Authorization: Bearer <token>`.
Hosted deployments that run `server:app` need the variable too, or they will not serve.

### Security

- **HTTP requires bearer-token authentication (SEC-019).** Applies to every path and method, on `--transport http`,
  `server:app` and `fastmcp run`. Failures get 401; a missing or invalid token stops start-up.
- **HTTP is selected explicitly (SEC-027).** `PORT` and `FASTMCP_TRANSPORT` no longer start it; `--port` or `--host`
  without `--transport http` is an error.
- **`pre-commit` dropped from the `dev` dependency group, removing `filelock` (44 advisories) from `uv.lock`.**
  `pre-commit`'s only locked consumer was its own `virtualenv`/`filelock`/`python-discovery` chain; CI never invoked
  the `pre-commit` CLI, so this has no effect on linting, type checking, tests or packaging. Anyone who wants the
  local git hooks in `.pre-commit-config.yaml` can still install `pre-commit` separately (e.g. `uv tool install
  pre-commit` or `pipx install pre-commit`) — it just isn't part of this project's locked, `uv sync`-installed
  toolchain anymore.
- **`dnspython` 2 advisories (CVE-2026-114605, CVE-2026-128089) remain unresolved on Python 3.10.** `dnspython` is a
  real runtime dependency (`fastmcp` → `fastmcp-slim[client]` → `email-validator` → `dnspython`), already resolved
  to the patched `2.9.2` on Python ≥3.11. No `dnspython` release ≥2.9.0 supports Python 3.10 (confirmed against
  PyPI release metadata), and `2.8.0` is the newest version compatible with the project's `requires-python = ">=3.10"`
  floor. Fully resolving this requires dropping Python 3.10 support; until that decision is made (see
  `docs/security/SECURE_DEVELOPMENT.md`), this is an accepted residual risk limited to the Python 3.10 environment.

### Added

- **OpenHoop day-export importer (`--source openhoop`, #95).** `adapt_openhoop` reads `openhoop_days.json` from
  [OpenHoop](https://github.com/DarioDML/OpenHoop), an open source app for WHOOP 5.0 and MG bands. Steps, time asleep,
  resting heart rate and HRV (RMSSD) are stored; the other ten metrics are counted as unsupported in `--report`. Tested
  against `sample_data/openhoop_sample.json`, made by OpenHoop's CLI from a simulated band.

### Fixed

- **A `daily_metrics` projection left behind by an interrupted write is now rebuilt (SEC-002).** Initialization
  (server start-up, imports, sync) checks it against `measurements` and rebuilds it in one transaction only if
  they differ; if that fails, nothing changes and initialization stops with an error. Read tools never repair. A
  server already running may serve stale days until it restarts or the next import or sync.
- A measurement whose timestamp SQLite cannot date no longer makes a projection rebuild fail; it is stored but
  not projected, as on the normal write path.

## [0.13.0] - 2026-12-28

Device model provenance and device-specific baselines, practical-significance evaluation for trends and period comparisons, streamlined first-run onboarding (`quantified-self-doctor --print-config`, per-user default DB path), read-only database access for read tools, evidence-backed importer compatibility docs, and strict final-answer scoring in the live agent eval.

**Upgrading:** this release migrates the database to schema version 13 (adding `device_model` to `measurements`). A database migrated to version 13 cannot be restored by an older release's backup tool.

### Added

- **Device-specific baselines (#99).** `get_baseline` accepts an optional `device_model`. Only days resting entirely
  on that model are used, taken unchanged from the daily projection; unknown-device and mixed days are excluded and
  counted in `device_filter`. A filtered claim never outranks the unfiltered one. Without the argument, results are
  unchanged. This is not sensor validation or cross-device calibration.
- **Device model provenance (#99, phase 1).** Measurements have an optional `device_model` (schema migration 13),
  filled only from explicit export fields: Apple Health `device`, Health Connect `metadata.device.model` and Garmin
  activity `deviceName`. Existing rows stay `NULL`. A change between known models is disclosed in `data_health` and
  caps claims (`device_model_changed_within_window`, `device_model_changed_between_windows`). Source priority,
  daily values and HRV algorithm checks are unchanged. A database migrated to version 13 cannot be restored by an
  older release's backup tool.
- **Strict final-answer checks in the live agent eval.** `python -m eval.agent --model <id> --strict` exits 1 when a
  scenario with an `answer` spec fails or is not scored. Traces, `scenarios.jsonl` and `summary.json` now report
  `PASS`, `FAIL` or `NOT_SCORED` per answer. Two false passes are fixed: text from a loop that never finished is no
  longer scored as the final answer, and an invented step count for an empty window now fails grounding. Checks on
  synthetic data do not establish clinical safety or medical reliability.
- **Health Auto Export `heart_rate` is now fixture-tested.** `docs/compatibility.md` previously marked this
  cell 🧩 (implemented, documented, but asserted by no test). A new test,
  `tests/test_health_auto_export_adapter.py::test_health_auto_export_heart_rate_is_persisted_with_provenance`,
  imports a synthetic fixture through the real adapter and checks the value, `bpm` unit, timestamp and source
  all the way through to the `measurements` table and the `daily_metrics` projection; the cell is now 🧪. No
  implementation changes were needed — the gap was in test coverage only.
- **`tests/test_compatibility_doc_consistency.py`** — fails the build if `docs/compatibility.md` has an
  ambiguous `TBD` table cell, if a 🔬 (real-export tested) cell names a provider with no real-data test evidence
  on disk, or if `docs/fixtures.md`'s per-provider fixture table names a `sample_data/` file or inline test file
  that does not exist.

### Changed

- **Trends and period comparisons can now reach `supported`.** A new practical-significance evaluator replaces
  their blanket `practical_not_evaluated` cap. A change must reach a per-metric minimum and stand out from the
  data's own scatter; a trend must also hold under a robust slope estimate. Detectable but small changes are
  `detectable_not_meaningful`. `heart_rate` and `hrv_ms` have no threshold and stay capped at `suggestive`.
  The thresholds are engineering heuristics, not clinically validated. `correlation` and `anomaly` are unchanged.
  Response schemas are unchanged; `must_state` can contain new reason codes. See
  [`docs/tools.md`](docs/tools.md#practical-significance-trend-window_comparison).
- **Evidence table corrected:** it listed a "top-3 points influence" check that was never implemented.
- **`quantified-self-doctor`** reports `PASS`/`WARN`/`FAIL` with next steps, checks schema version and integrity, accepts `--db-path`, prints a client configuration with `--print-config`, and exits 1 on any `FAIL`.
- **Streamlined onboarding:** one quick start in the README, with a new [getting-started guide](docs/getting-started.md) and an end-to-end onboarding test.
- **`docs/compatibility.md` rewritten to be evidence-backed.** Every `TBD` cell is replaced with a precise
  status (🔬 real-export tested, 🧪 fixture-tested, 🧩 implemented but not fixture-tested, or ❌ not provided by
  the source), the table now covers all nine importers plus CSV instead of five, "Not supported: Garmin,
  Fitbit" is removed (both have full adapters, tests, and in Fitbit's case real-export validation), the
  nonexistent "Body fat (%)" row is replaced with a note that `body_fat` is not a registered metric, and "Mood
  (1-5)" is corrected to the registry's actual 1-10 scale. A new Evidence section names the exact test function
  backing every claim.
- **`docs/fixtures.md`'s per-provider fixture table filled in.** Documents which fixtures are committed files
  under `sample_data/` versus built inline in a test function (Oura, Health Connect and Google Fit have no
  committed fixture file), and corrects "Adding a fixture" to say only the CSV/Apple Health pair is produced by
  `generate_sample_data.py` — every other provider fixture is handwritten to match that vendor's documented
  export shape.
- **`docs/adapter-validation.md` gained a path for reporting a successful validation**, not just a problem: a
  device owner whose import matched their provider's app now has concrete wording for the counts-only
  [Import check](https://github.com/Thecimal/quantified-self-mcp/issues/new?template=import_report.yml) issue
  (metrics and day counts, never values) instead of only being told to "record it in compatibility.md".

### Fixed

- A database created by an installed package no longer defaults to a location inside `site-packages`, where rebuilding the environment could delete it. New installs use the per-user data directory; a database already inside `site-packages` stays in use.
- `quantified-self-init-db --demo` no longer writes synthetic data into a database that holds anything but demo data.

### Security

- Tools that only read now open the database read-only. Schema setup and migrations run once at server start-up, which now fails if the database cannot be initialized.

## [0.12.1] - 2026-12-23

Security hardening for `quantified-self-sync`, clearer importer validation documentation, and a SQLite-only regression guard.

### Security

- **`quantified-self-sync` no longer prints a stored credential** (CodeQL `py/clear-text-logging-sensitive-data`). `connect listen --show` printed the webhook token from the keychain on demand, so any captured output (CI logs, terminal recordings, a service journal) could hold a credential that writes to the database. The option is removed: a new token is printed once, when it is generated, and only to an interactive terminal (otherwise the command refuses before generating anything). A lost token is replaced with `connect listen --rotate`. `credentials.secret_source()` is renamed `credential_location()`: it only ever returned "env", "keychain" or nothing, but its name made the output of `status` look like a secret to static analysis.

### Changed

- **README refined** — consolidated importer support and validation status into a single four-tier taxonomy (*Implemented*, *Fixture-tested*, *Real-export-tested*, *Independently validated*) and documented the one-time interactive token display and `--rotate` workflow for `quantified-self-sync connect listen`.

### Added

- **SQLite-only storage guard** — added a regression test asserting that tracked project files and package dependencies stay strictly SQLite-only (`sqlite3` + optional `sqlcipher3`).

## [0.12.0] - 2026-12-20

Live auto-sync: Oura data is pulled and Apple Health data pushed from the phone straight into the local database, with no manual exports, through the same import pipeline as a file. This release also brings two security changes that alter behaviour on upgrade: an invalid `HEALTH_PRIVATE_FIELDS` now stops the server, and the HTTP transport validates `Host` and `Origin`. See Upgrading.

**Upgrading:** this release migrates the database to schema version 12, which adds the `sync_state` table. Older releases open a migrated database with a warning and leave it as it is.

**Upgrading:** the server now refuses to start if `HEALTH_PRIVATE_FIELDS` names a metric it does not know. Check the value against the error message, which lists the valid names.

**Upgrading (HTTP transport only):** requests are now refused with 403 unless their `Host` is `localhost`, `127.0.0.1`, `::1` or listed in the new `HEALTH_HTTP_ALLOWED_HOSTS`, and any request carrying an `Origin` is refused unless it is listed in the new `HEALTH_HTTP_ALLOWED_ORIGINS`. A deployment reached under another name (a non-loopback `FASTMCP_HOST`, a reverse proxy, `uvicorn server:app` on a platform) must set `HEALTH_HTTP_ALLOWED_HOSTS`, except for a Fly.io / Manufact app's own `<FLY_APP_NAME>.fly.dev` hostname, which is trusted automatically; a browser-based client must have its exact origin in `HEALTH_HTTP_ALLOWED_ORIGINS`. stdio is unaffected.

### Added

- **Live auto-sync (`quantified-self-sync`)**: sync without manual exports, with storage, credentials and analytics kept local. Everything it fetches goes through the existing adapters, the canonical contract and the import path (`init_db.import_adapted`, extracted from `init_health_db` without changing it). Deduplication, provenance, source resolution and evidence checks therefore treat synced data exactly like a file import, and a sync that overlaps an earlier import of the same source does not double-count.
  - **Oura v2 connector**: pulls `daily_activity`, `sleep` and `workout` incrementally from a per-stream cursor (first sync: last 30 days, `--days`; then from two days before the cursor, because Oura revises recent days), following `next_token` pages. Oura retired personal access tokens in December 2025, so `connect oura` runs OAuth2 (authorization code with PKCE) through a loopback redirect on `127.0.0.1:8789` and refreshes and rotates the token automatically. `QS_OURA_TOKEN` accepts an existing bearer token. Oura's `daily_sleep` and `daily_readiness` hold only scores, which no tracked metric represents, so sleep values come from the `sleep` collection.
  - **Apple Health webhook receiver**: `listen` accepts Health Auto Export / iOS Shortcut JSON on `POST /ingest/apple-health` (bearer token, 16 MiB cap, `127.0.0.1:8787` by default) and loads it like `--source health-auto-export`. `GET /health` reports only `{"status": "ok"}`.
  - **Native scheduling**: `schedule install --every 6h` writes and loads a launchd agent (macOS) or a systemd --user timer (Linux); `schedule uninstall` removes it. No credential is written into the job.
  - **Credentials** are kept in the OS keychain through the optional `keyring` package (`pip install 'quantified-self-mcp[sync]'`), or read from `QS_<PROVIDER>_TOKEN`-style environment variables. They are never stored in `health.db` or a file, and a plaintext keychain backend is refused.
  - **`sync_state` table** (schema migration 12): cursor, last success, status and a sanitised last error per (provider, stream); `quantified-self-sync status` shows it.
  - **Connector framework**: `connectors/` (registry, `SyncConnector` protocol, `run_sync`, OAuth2 PKCE loopback helper, HTTPS-only stdlib transport) and [docs/adding-a-connector.md](docs/adding-a-connector.md). Tests use a mocked API and an in-memory keychain and make no network calls (`tests/test_sync_connectors.py`).

### Fixed

- **HTTP deployments on Manufact / Fly.io were refused with 403** after Host validation was added: the platform's proxy sends the app's public `<FLY_APP_NAME>.fly.dev` hostname, which was not in the allowlist. That exact hostname, taken from the platform's `FLY_APP_NAME`, is now trusted automatically; other names still need `HEALTH_HTTP_ALLOWED_HOSTS`.
- **FastMCP 4.2.10 rejected explicitly trusted hosts with 421**: from that release, `mcp.run(transport="http")` turns FastMCP's own Host/Origin guard on for loopback binds, ahead of this project's guard and without its allowlists. It is now always switched off, since this project's stricter guard replaces it.

### Security

- **`HEALTH_PRIVATE_FIELDS` fails closed** — an unknown name (a typo such as `weight` for `weight_kg`, a different case such as `Mood`, or a separator other than a comma) used to be logged and ignored, so the server ran with that metric exposed. It now raises an error naming the unknown fields and listing the valid ones, and the server stops before accepting any tool call. Valid, empty and unset values behave as before (`tests/test_private_fields_config.py`).
- **HTTP transport validates `Host` and `Origin` (DNS rebinding, SEC-026)** — the HTTP transport (and the `server:app` ASGI app) checked neither header, so a web page could use DNS rebinding to make the owner's browser call every tool on the loopback server. Requests are now refused with HTTP 403 before reaching MCP unless the `Host` hostname is trusted and any `Origin` exactly matches a trusted origin (scheme, host and port). Matching is exact (IPv6 and case normalized; no wildcards, suffix or substring matching), no origin is trusted by default, a request without `Origin` is still accepted, and an invalid allowlist entry stops the HTTP server from starting. This is not authentication: HTTP still has none (`tests/test_http_transport_exposure.py`).

## [0.11.2] - 2026-12-19

Documentation and package metadata only; no code changes.

### Changed

- **README corrected and made portable** — the metrics table no longer lists body fat or workout calories (neither is tracked), gives mood's real 1-10 scale, adds heart rate, and describes one-source-per-day resolution instead of "deduplication". Links are absolute and the callouts plain Markdown, so the PyPI page no longer has broken links or literal `[!TIP]` markers.
- **Package and registry metadata** — a descriptive PyPI summary naming the supported sources, more keywords, classifiers, and Documentation and Discussions links; the MCP Registry description now names Garmin and Fitbit; `llms.txt` describes the claim tiers, source resolution, HRV algorithm handling and real-data testing.

## [0.11.1] - 2026-12-19

**Upgrading:** if you imported a Fitbit export, re-run the import after upgrading. Some nights were counted twice (see Fixed); re-importing replaces them with the corrected values.

### Added

- **Real-data tests for the Fitbit importer** — `tests/test_real_data_pmdata.py` checks the importer against PMData's real Fitbit exports from 16 people, recomputing every daily value from the raw files independently of the importer. The data is not in the repository (`license.txt` says CC BY-NC 4.0, and it is real health data): `scripts/fetch_pmdata.py` downloads it outside the checkout, and the tests are skipped unless `QS_PMDATA_DIR` is set. See [docs/fixtures.md](docs/fixtures.md#real-data-tests).
- **Adapter validation tooling** — two issue templates: *Import check* shares only the `--report` summary of an import (counts, never health values); *Import problem* reports a confirmed mismatch with a sample trimmed and sanitized by the new `scripts/sanitize_export.py` (shifts dates by whole weeks, renames sources, pseudonymizes record ids, drops device and personal fields; best effort, not anonymity). The procedure is in [docs/adapter-validation.md](docs/adapter-validation.md).

### Fixed

- **Fitbit sleep logs repeated in an export are counted once** — real Fitbit exports list some sleep logs twice under the same `logId` (identical except for the rolling `thirtyDayAvgMinutes`), and `--source fitbit` added both, doubling the night (one real night became 24.4 h). A log whose measured fields repeat is now counted once; one whose fields differ under the same `logId` keeps both, with a warning. Sleep minutes are also no longer rounded per log before adding, which lost up to 0.01 h per extra log. Re-import a Fitbit export to correct stored nights.

## [0.11.0] - 2026-12-18

**Upgrading:** this release migrates the database (schema version 11) and marks every HRV value already stored as `unknown`, since the field it came from was never recorded. Re-run the import for each HRV source so each value records its measurement algorithm; until then, HRV from more than one source cannot be analysed together and the analysis tools return `incompatible_statistics` for it. Once migrated, a database is left as it is by 0.10.x.

### Added

- **Reproducible retrieval benchmark** — `scripts/benchmark_retrieval.py` measures `read_health_data` over a real MCP stdio session against an isolated `--demo` database, checks every response against independent read-only SQLite queries, and writes JSON and Markdown reports (`eval/benchmarks/retrieval/`, `tests/test_benchmark_retrieval.py`).

### Fixed

- **SDNN and RMSSD HRV are no longer combined (P0)** — `hrv_ms` held SDNN (Apple Health and the HealthKit-based apps) and RMSSD (WHOOP, Oura, Health Connect) under one name, and every analysis treated them as one series: a device switch read as a change in HRV, and a baseline, trend, anomaly scan, comparison or correlation could average two different statistics. The daily projection could also average both into one day's value when one source name carried both. The existing `mixed_statistics` flag only reported this afterwards, in the source-coverage matrix, from a per-importer guess; it never stopped a calculation. Now:
  - Every HRV observation records `hrv_algorithm` (`sdnn`, `rmssd` or `unknown`) and `source_field`, set from the provider field the value was read from, never from a device or importer name (see [docs/importing.md](docs/importing.md#hrv-measurement-algorithm)). Garmin's `hrvValue` and `lastNightAvg`, Health Connect's generic `HeartRateVariabilityRecord`, a bare Fitbit HRV value, CSV columns and manual logs state no statistic and are `unknown`; Garmin is no longer assumed to be RMSSD.
  - The projection aggregates one (source, algorithm) per day; an `unknown` value is further kept apart per importer and source field. `daily_metrics.hrv_algorithm` records which.
  - `get_baseline`, `calculate_metric_trend`, `detect_metric_anomalies`, `compare_metric_periods` (both periods checked together), `find_metric_correlation` and `explain_metric_change` refuse, with the new error code `incompatible_statistics`, a window whose HRV observations are not one statistic: SDNN with RMSSD, `unknown` with either, or `unknown` values of different source or field. The check reads every observation in the window, so a source priority that hides one algorithm from the projection does not get around it. Nothing is computed, so no claim is made.
  - `get_recent_changes` and `explain_metric_change` leave such a metric out and list it in the new `incompatible_metrics`; it is also left out of the missingness covariates of other metrics. `read_health_data` returns the rows but a null `hrv_ms` summary, with the new `hrv_compatibility`. `get_metric_history` returns the points with `hrv_compatibility` and `hrv_algorithm_by_date`. Successful analyses report the algorithm used in `hrv_algorithm`. `read_measurements` rows carry `hrv_algorithm` and `source_field`; `get_metric_provenance` breaks HRV down per (source, algorithm) and no longer calls an SDNN/RMSSD difference a source conflict. All response changes are additive.
  - `source_coverage` derives `mixed_statistics` and `statistics` from the stored algorithms; `KNOWN_STATISTICS` is removed.
  - Schema migration 11 adds the columns and marks every existing HRV observation `unknown` (its provider field was never recorded), then rebuilds the projection. No observation is removed or changed otherwise. Re-import each source to record its algorithm: re-imported rows replace the unknown ones. Until then, historical HRV from more than one source cannot be analysed together.
  - README no longer describes HRV as "RMSSD/SDNN normalized": no normalization exists or is attempted.

- **WHOOP records with `timezone_offset: "Z"` are imported** — WHOOP's v2 API documents `Z` as a valid offset, but `--source whoop` accepted only `+hh:mm` / `-hh:mm`. It skipped every such sleep and workout, and then each recovery that depended on a skipped sleep. `Z` is now read as UTC. Re-import the same file to recover skipped records.
- **Selectively missing data now limits claims** — the existing missing-not-at-random test was never given anything to compare against, so a metric logged mostly on good days could be reported as `supported`. Baseline, trend, period comparison and correlation claims now test missing days against the other non-private metrics (Bonferroni-corrected) and add `missing_correlates_with_<metric>` to `must_state`. Finding no association does not prove the data is missing at random.

## [0.10.1] - 2026-12-12

### Added

- **HealthSave CSV/JSON importer (`--source healthsave`)** — added `adapt_healthsave` for the long-format CSV and JSON files exported by the iOS HealthSave app (#92, thanks @umutkeltek), keeping only the deduplicated day total for steps, water and exercise time, preferring workouts over `apple_exercise_time`, and preserving per-row source and UTC offset (`tests/test_healthsave_adapter.py`, `sample_data/healthsave_sample.csv`). `KNOWN_STATISTICS` registers `healthsave` HRV as `sdnn`.

## [0.10.0] - 2026-12-12

### Security

- **Interrupted imports no longer commit partial changes** — `db/invariant.py: bulk_insert_measurements` rolls back on any `BaseException`, so Ctrl-C during the database phase of an import leaves existing rows unchanged.
- **Simultaneous imports no longer double data** — `logic.import_measurements` holds an advisory per-database lock (`<db>.import-lock`) while it compares and writes.
- **v7 migration is re-runnable after an interruption** instead of failing every later start with `no such column: steps`.
- **Owner-only files** — new databases (and their `-wal`/`-shm`), backups, restored databases, `*.pre-restore-*` copies and CSV exports are created `0600`; newly created data and backup directories are `0700`. Existing files keep their modes.
- **Backup and restore** — `create_backup` publishes with a hard link so it can never overwrite a file that appears at the destination; `restore_backup` swaps the restored file in atomically, so the database path is never empty during a restore.
- **`export_health_data_csv` refuses symbolic links** at the export file and the `exports/` directory (`O_NOFOLLOW`).
- **Zip bombs** — archive members read into memory are limited to 512 MiB, and any member inflating more than 300x (above 64 MiB) is refused (`import_adapters._check_zip_member`).
- **Health Connect** exports containing non-object records skip them instead of aborting the import.
- **Error text** — `imports.error` records only the exception class for load-stage failures, and the `health://day/{date}` resource no longer returns raw database error text.
- **Write-tool input limits** — `log_measurement` and `log_workout_session` reject over-long text and control characters, `log_workout_session` stores a canonical date and bounds duration, heart rate and start time, and `get_recent_changes`/`find_metric_correlation` bound `days`/`lag_days`. Inputs that used to be accepted may now be rejected with an `invalid_*` error.
- **Docs** — `SECURITY.md` and `docs/security/` now describe the threat model, data flow, incident response, secure development and an internal (non-certified) readiness assessment; README statements about telemetry and private fields were corrected.

### Added

- **Privacy-safe MCP tool-routing observability** — `telemetry.py` adds a FastMCP middleware (registered in `server.py`) that records every tool call centrally as an allowlisted record: tool name, success, duration, a closed-set error category, request id, timestamp, and the evaluator's correlation label and version. Arguments, results, prompts and error messages are never read, an unknown tool name is not recorded, and a telemetry failure never affects a tool. Records are kept in a bounded in-memory buffer; `QS_TOOL_TELEMETRY_PATH` opts in to an owner-only JSON-lines file. `eval/agent/routing.py` classifies each call against the scenario's explicit expectations (`correct`, `broad_tool`, `incorrect_tool`, `missing_required`, `unclassified`) using a new optional `routing:` block, and writes a deterministic `routing_report.json` (also `python -m eval.agent --routing-report RUN_DIR`). Five scenarios now mark `read_health_data` as broad. No tool name or argument schema changed (`tests/test_tool_telemetry.py`, `tests/test_agent_routing_eval.py`).
- **WHOOP canonical-ingestion regression tests** — `tests/test_whoop_canonical.py` pins what the WHOOP adapter's contract guarantees beyond the parsing tests: the exact provider ids (`WHOOP/sleep:<id>`, `WHOOP/workout:<id>`) and the recovery identity derived from `cycle_id` and `sleep_id` (none invented for a blank or over-long id), the exact timezone each record keeps (a recovery takes its sleep's, a zero offset is `UTC`), a recovery kept or dropped as one record under the real validator, a recovery whose sleep the contract rejected, repeated records not inflating the canonical records, and the local day around midnight. No adapter behavior changed.
- **Fitbit Takeout importer (`--source fitbit`, #83)** — added `adapt_fitbit` supporting `.zip`, extracted directories, JSON (`steps-*.json`, `sleep-*.json`, `resting_heart_rate-*.json`, `heart_rate-*.json`, `weight-*.json`, `exercise-*.json`), and CSV HRV/RHR summaries routed through `ingest.normalize_batch` with `source="Fitbit"` provenance (`tests/test_fitbit_adapter.py`).
- **Garmin Connect GDPR / CSV importer (`--source garmin`, #76)** — added `adapt_garmin` supporting `.zip`, `DI_CONNECT/` directories, `UDSFile_*.json`, `*_sleepData.json`, `*summarizedActivities.json`, biometric weight/HRV JSON, and `Activities.csv`, routed through `ingest.normalize_batch` with `source="Garmin"` / `deviceName` provenance (`tests/test_garmin_adapter.py`).
- **Health Auto Export JSON importer (`--source health-auto-export`, #78)** — added `adapt_health_auto_export` supporting `{"data": {"metrics": [...], "workouts": [...]}}` exports with unit conversions (`lb`, `L`, `fl_oz_us`), per-sample `source` & UTC offset preservation, and `apple_exercise_time` vs. `workouts` deduplication (`tests/test_health_auto_export_adapter.py`).
- **HRV statistic registry updates (`source_coverage.py`)** — registered `fitbit` (`rmssd`), `garmin` (`rmssd`), and `health-auto-export` (`sdnn`) in `KNOWN_STATISTICS`.
- **Docs & README polish** — highlighted `--demo` and 100% local inference (`LM Studio` / `Ollama`) at the top of `README.md`, added `docs/assets/demo.svg`, and added `docs/apple-health-auto-sync.md`.

## [0.9.0] - 2026-12-01

### Added

- **Canonical ingestion contract across all remaining importers** — completed the migration onto `ingest.normalize_batch` for `adapt_whoop`, `adapt_oura`, `adapt_google_fit`, and `init_db.py`'s CSV reader (`_load_csv_rows`), unifying bounds checking, canonical unit normalization, and rejection handling across every import source in the project (`tests/test_adapters_canonical.py`):
  - **WHOOP (`adapt_whoop`)** — routes sleep, workout, and recovery records through `ingest.normalize_batch`, preserves UTC offsets (`"UTC"` / `±HH:MM`) and `WHOOP/...` `source_record_id`s on `AdaptedImport.canonical_records`, enforces atomic acceptance across recovery pairs (`resting_heart_rate` + `hrv_ms`), and keeps output independent of input record order.
  - **Oura (`adapt_oura`)** — validates all extracted sleep, HRV, resting heart rate, step, and workout observations through `ingest.normalize_batch` and emits `AdaptedImport.canonical_records` with `Oura/...` `source_record_id`s when record IDs are present.
  - **Google Fit (`adapt_google_fit`)** — validates `All Data` JSON points, `All Sessions` JSON sessions, and `Daily activity metrics.csv` rows through `ingest.normalize_batch`, normalizes timestamps to naive local wall-clock time with UTC offset in `canonical_records.timezone`, avoids double-counting covered days/metrics across `canonical_records`, and falls back to valid CSV/session entries when a primary reading is rejected.
  - **CSV (`init_db._load_csv_rows`)** — validates all non-empty CSV observations through `ingest.normalize_batch` with atomic row rejection and `INT_METRIC_KEYS`-driven integer coercion.

### Fixed

- **Google Fit local timestamp serialization** — `adapt_google_fit` now emits naive local wall-clock timestamps (`YYYY-MM-DDTHH:MM:SS`) in `raw_measurements` and `canonical_records` (carrying the UTC offset in `CanonicalRecord.timezone`), aligning day bucketing with SQLite's `date(timestamp)`.
- **MCP Registry publishing & metadata** — tightened `server.json` description within the 100-character registry limit and added a manual `workflow_dispatch` MCP Registry publish workflow (`.github/workflows/publish-mcp.yml`).

## [0.8.4] - 2026-11-30

### Added

- **Canonical ingestion contract for Apple Health imports** — `adapt_apple_health` now maps each mapped quantity record (steps, resting heart rate, heart rate, HRV SDNN, body mass, exercise time, dietary water) and each asleep sleep interval to a canonical observation and validates it through `ingest.normalize_batch` before aggregation, in batches so large exports stay streamed. The daily aggregates, the stored raw observations and the per-source sleep day totals are made of the accepted observations only, which are returned as `AdaptedImport.canonical_records` with `sourceName` provenance, the original UTC offset of each timestamp and, only where an app wrote an `HKExternalUUID` metadata entry, a source record id. Exact duplicates of a record with such an id are counted once; a changed record under one id keeps both versions with no id. Day bucketing, unit conversions (lb, L), sleep source separation, unsupported-type reporting and stored rows are unchanged for valid input. A unit that is not the metric's canonical one (other than lb and L, which are converted) and a single sleep interval over 24 h are now rejected instead of being summed in (`tests/test_apple_health_canonical.py`). Google Fit, WHOOP, Oura and the CSV reader are still on the legacy path.
- **Direct Apple Health `.zip` streaming import** — `adapt_apple_health` and `detect_adapter` now stream `export.xml` directly from an Apple Health `export.zip` archive (`quantified-self-init-db export.zip`), avoiding manual extraction of multi-hundred-MB XML files (`tests/test_import_adapters.py`).

### Changed

- **Updated banner, docs, and metadata clarity** — replaced the README hero graphic with a clean SVG architecture banner ([`docs/assets/banner.svg`](docs/assets/banner.svg)), clarified local SQLite storage vs. local/cloud LLM inference (`LM Studio` / `Ollama` vs. `Claude Desktop` / `Cursor`), documented exact heuristic thresholds and current `suggestive` ceilings in `docs/tools.md`, fixed Oura auto-detection wording in `docs/importing.md`, and aligned `README.md`, `server.json`, and `llms.txt` with all implemented adapters.

## [0.8.3] - 2026-11-29

### Added

- **Google Fit Takeout import adapter (`--source google-fit`)** — imports Google Fit exports from Google Takeout (`.zip`, extracted `Takeout/Fit/` directory, `Daily activity metrics.csv`, `All Data/*.json`, or `All Sessions/*.json`), mapping `steps`, `heart_rate`, `weight_kg`, `sleep_hours`, `workout_minutes`, and `water_ml` with `source="Google Fit"` provenance. When both granular JSON files and `Daily activity metrics.csv` are present, the daily CSV only backfills uncovered days/metrics to avoid double-counting.
- **Permission-boundary evaluation layer in `eval/agent/`** — added deterministic offline `permission` scoring (`eval/agent/permissions.py`) classifying all 20 MCP tools (`refuses` / `redacts_values` / `redacts_rows` / `excludes`), 21 permission scenarios (`eval/agent/scenarios/permission.yaml`), negative leak tests, and `--strict` coverage enforcement (`tests/test_agent_permission_eval.py`).
- **Canonical ingestion contract for Health Connect imports** — `adapt_health_connect` now maps supported records (steps, heart rate, resting heart rate, HRV, weight, exercise sessions, sleep sessions and stages) to canonical observations and validates them through `ingest.normalize_batch` before aggregation, returning validated `AdaptedImport.canonical_records` with `metadata.dataOrigin` provenance, original UTC offsets, and `metadata.id` source record IDs, and rejecting out-of-bounds individual readings prior to daily rollups (`tests/test_health_connect_canonical.py`).

### Fixed

- **Private-only-day metadata leaks under `HEALTH_PRIVATE_FIELDS`** — `export_health_data_csv` no longer emits all-blank rows or counts days that only hold private metrics, and `get_import_status` / `get_data_status.latest_import` now return `null` for the four `coverage_*` span fields when any metric is private (`tests/test_permission_regressions.py`).
- **`python -m pytest` invoking `server.main()`** — `server.main()` now ignores `sys.argv` when `argv[0]` points inside the `pytest` package (not only launchers named `pytest*`), preventing `ArgumentParser` failures in `tests/test_http_transport_exposure.py`.

### Changed

- **Clarified local privacy & cloud LLM wording** — updated `README.md` and `docs/clients/android-health-connect.md` to explain local SQLite storage versus data sent to cloud LLM providers via tool calls, and documented Google Fit Takeout in `docs/importing.md` (plus a Community & Discussions link in the `README.md` top navbar).
- **Dev dependency updates** — updated `mypy>=2.4.1` and `types-pyyaml>=6.0.12.20261122` in `requirements-dev.txt`.

## [0.8.2] - 2026-11-22

### Changed

- **MCP Tool Surface Context Cost Optimization (P1)** — trimmed verbose descriptions across all 20 MCP tools, moving architectural exposition out of the model prompt surface while preserving all validation rules, safety constraints, and behavioral contracts.
- **Protocol-Level Safety Caveat Visibility** — relocated critical data integrity and privacy caveats from dead "Returns:" sections (which FastMCP strips from serialized tool descriptions) directly into the main description body, ensuring LLMs always receive required warnings.

### Added

- **Tool Surface Measurement & Regression Suite** — added `scripts/measure_tool_surface.py` to deterministically calculate serialized tool schema size and approximate token usage offline. Added `tests/test_tool_surface_size.py` with tight token and character budgets to prevent prompt bloat regressions.
- **Deterministic Agent Answer Evaluation (`eval/agent/answers.py`)** — offline, deterministic scoring for interpretation and grounding layers against an `answer` specification. Validates hedging of suggestive evidence, disclosure of stale/conflicting sources, avoidance of causal claims for correlations, and prevents zero-filling for missing data windows. Includes synthetic evaluation scenarios in `scenarios/answers.yaml`.

## [0.8.1] - 2026-11-14

### Fixed

- **CLI `--help` and `--version` blocked instead of exiting** — running `quantified-self-mcp --help` or `--version` previously passed arguments straight into FastMCP's stdio transport, causing the process to block waiting on stdin. Added standard CLI argument parsing with `argparse` so help, version, and unknown flags exit immediately without launching the server or reading from stdin.

## [0.8.0] - 2026-11-14

### Added

- **`--demo` CLI flag on `quantified-self-init-db`** — seeds 60 days of realistic synthetic health data ending
  yesterday, allowing immediate local testing with MCP clients without requiring an external export. Bundles
  `sample_data/` in the distribution wheel.
- **Official MCP Registry integration** — added validated `server.json` schema metadata, ownership verification marker
  in `README.md`, and automated registry publishing via GitHub Actions in `.github/workflows/publish.yml`.
- **Documented Oura Ring API (v2) adapter** — added Oura to `docs/importing.md` and CLI flags reference.

### Fixed

- **`get_data_status` said CURRENT while a metric had stopped arriving** — the status and `latest_data` came
  from the newest day of any metric, so steps logged daily kept the database CURRENT while HRV, sleep or any
  other metric had not been updated for weeks, and a client had nothing to tell it so. The result now carries
  `stale_metrics`: each metric whose own latest day trails today by more than its threshold (`stale_after_days`,
  or 30 days for weight and workouts, as in the coverage matrix and the analytics' data health), most behind
  first. It is based on the day a value is for, not when it was imported, so a backfill imported today does not
  make old data look current. The status itself is unchanged, and the new field is additive (empty when every
  metric is current). No migration is needed.

## [0.7.0] - 2026-11-12

### Added

- **`PROVENANCE` evidence dimension evaluator** — added a dedicated provenance dimension evaluator in `qs_evidence/provenance.py` that assesses source consistency and detects unranked source conflicts or source switches across evaluation windows. Registered across all analyses in `qs_evidence/registry.yaml` with `on_not_assessed: cap`.
- **MCP-boundary evidence regression test suite** — added `tests/test_evidence_contract_mcp.py` testing evidence contract adherence, claim sound tiers, and provenance caveat enforcement across all public analytics tools.

### Fixed

- **Source provenance and unranked conflicts were not carried into `ClaimDecision`** — analytical tools (`get_baseline`, `get_metric_trend`, `compare_metric_windows`, `detect_anomalies`, `find_metric_correlation`, `explain_metric_change`, and `get_recent_changes`) previously surfaced source conflicts in `data_health` but did not thread them into `ClaimDecision`, allowing baseline and trend claims to return `tier=supported` with empty `must_state` even when the underlying window had conflicting data sources. Provenance is now evaluated and threaded across all analytics tools; unranked source conflicts cap claim confidence and mandate caveats in `must_state`.

## [0.6.0] - 2026-11-05

### Added

- **Agent-eval negative routing test suite (`should_not_use`)** — added 20 negative routing scenarios across all
  registered tools in `eval/agent/scenarios/negative_routing.yaml`, ensuring external LLM agents do not invoke
  destructive or unsuited tools when answering factual, analytical, or status questions. Coverage now reflects
  20/20 `should_not_use` scenarios.
- **FastMCP Pre-baked Prompts (`weekly_health_review` and `doctor_visit_prep`)** — clients can now invoke
  standardized health review prompts. `weekly_health_review` guides multi-turn assistant reviews through data health,
  recent changes, baselines, and anomalies with evidence guardrails. `doctor_visit_prep` produces structured vitals
  and activity briefs formatted for clinician appointments with medical disclaimers.
- **Oura Ring API (v2) import adapter (`--source oura`)** — parses Oura export and API JSON payloads
  (arrays, `{"data": [...]}`, or multi-endpoint collections) into daily metrics and raw measurements stamped with
  provenance (`source="Oura"`). Maps `sleep_hours` (from total sleep duration), `steps` (from daily activity),
  `resting_heart_rate` (from sleep lowest heart rate or readiness), `hrv_ms` (average HRV RMSSD), and
  `workout_minutes` (from workout sessions). Auto-detected on `.json` exports with Oura signatures.

### Fixed

- **Apple Health import dropped valid per-source sleep when the cross-source sum exceeded 24 h** — when multiple
  sources recorded sleep intervals whose sum exceeded 24 hours (e.g. two apps recording long nights), the
  importer previously validated the cross-source sum in the daily row against the 0–24 h bound, causing the entire
  day to be skipped and discarding all per-source observations. The importer now validates each source's day total
  individually with `_check_observation_bounds`, skipping only an offending source-day while storing valid source
  records, and omits the cross-source sum from day rows when multiple sources are present.
- **`log_measurement` accepted units that conflict with metric canonical units** — `log_measurement` accepted
  any arbitrary `unit` argument (e.g. `lb` for `weight_kg` or `L` for `water_ml`) and stored the value unconverted,
  corrupting daily aggregations, baselines, and trend analyses. It now validates that any provided non-empty unit
  matches the canonical unit declared in `metric_registry.py` (case-insensitive), raising an invalid metric value
  tool error if there is a conflict. Omitted units and metrics without a canonical unit (such as `mood`) remain
  supported.
- **`get_metric_provenance` reported agreeing sources as conflicting for sum metrics** — `get_metric_provenance`
  previously compared each source's average reading across the day. For metrics aggregated by `sum` (steps,
  sleep, water, workout minutes), the average reading depends on how many records each device logged rather
  than the day total, causing two devices that agree on total steps (e.g. 1000 in two 500-step chunks vs 1000
  in one) to be flagged as conflicting. Conflicts are now evaluated using each source's day total for sum
  metrics, while retaining average-based comparison for mean and last metrics. Source values, counts, and
  schema outputs remain unchanged.
- **Health Connect days ignored the record's time zone** — the importer took each record's date from its
  timestamp string, so a `Z` (UTC) timestamp was filed under the UTC date: at UTC+02:00 a step count at
  00:30 local (`22:30Z`) landed on the previous day, and an evening one at UTC-08:00 on the next. Records
  are now placed by their own offset field (`startZoneOffset` for steps, heart rate, exercise and sleep;
  `zoneOffset` for resting heart rate, HRV and weight): the instant is converted to that offset once, then
  the date is taken. A record with no valid offset field, or a timestamp with no offset, behaves as before,
  so existing imports are unchanged. Re-importing an export that contains records near local midnight
  moves them to their correct day. No migration is needed.
- **The tool reference named arguments, defaults and capabilities the tools do not have** — `docs/tools.md`
  documented `window_days`, `baseline_days`, `threshold_std`, `target_date`, `metrics` and `filename`
  parameters, a `get_recent_changes` window of 14 days, an `explain_metric_change` bundle described as
  causal, an IQR and normal range from `get_baseline`, and calories, distance and an end time for workout
  sessions, none of which exist, so a call written from it failed validation (the real arguments are
  `start_date`/`end_date`, `threshold`, `days` and `date`; defaults for `limit`, `stale_after_days` and
  analysis windows were also wrong). It now matches the registered tools. `aggregate_measurements` also told
  clients to look for a `method` field in `get_baseline`'s output, which has none; its description now states
  how each metric is rolled up into a day (summed, averaged or latest reading). A test compares every
  documented signature and default with the live tool schemas. No tool behavior changed.
- **A source conflict on the last day of a window could go uncounted** — `explain_metric_change`'s
  count of days where sources disagreed (`conflicting_days`) bounded its window with
  `<last day>T23:59:59`, so a reading in that last second with fractional seconds (`23:59:59.5`, which the
  timestamp format allows and WHOOP imports can carry) fell outside it, although the daily view counted it
  on that day. The window now ends at the end of its last day, the same day boundary the daily view uses.
  Readings at any other time are counted exactly as before.
- **Workout sessions ignored `HEALTH_PRIVATE_FIELDS`** — `read_workout_sessions` and
  `log_workout_session` returned a session's `duration_minutes` even with `workout_minutes` private, and
  its average and maximum heart rate even with `heart_rate` private, though every other tool nulls,
  refuses or skips a private metric (and `explain_metric_change` already nulled a quoted session's heart
  rate). Both tools now return null for those fields when their metric is private; the stored session is
  untouched, and with no private fields set nothing changes. `duration_minutes` in the session schema is
  therefore nullable.

### Changed

- **`get_recent_changes` is about four times faster on a multi-year database.** It read each metric's
  recent and baseline windows with 18 separate reads, and every read re-ran the schema and trigger
  setup before a query that itself takes well under a millisecond; that setup was about 80% of the
  call. It now reads every metric over both windows in one query. On three years of daily data (1,095
  days, 9 metrics) a call went from about 160 ms to about 40 ms, with identical results, the same
  evidence and confidence decisions, and the same privacy filtering.

### Fixed

- **Health Connect steps, workouts and sleep from two apps were added together** — the importer summed
  every `StepsRecord`, `ExerciseSessionRecord` and `SleepSessionRecord` of a day whichever app wrote it
  and stored one total under the importer's name, ignoring `metadata.dataOrigin`. A walk recorded by two
  apps (a fitness app and the phone vendor's health app) therefore counted twice, and neither app's
  name reached the database. These three metrics are now stored one day total per data origin, under
  the origin's package name, so the daily view picks one origin's total instead of adding them, as it
  already does for Apple Health. Nothing is merged because values or times match: both origins' rows
  are kept, records of one origin still add up, a record repeated with the same id is still counted
  once, and a record with no `dataOrigin` is stamped with the importer's name (no origin is invented).
  Re-importing the same export changes nothing; re-importing over a database imported earlier replaces
  the old summed row in place. Heart rate, resting heart rate, HRV and weight are unchanged. No
  migration is needed.
- **Apple Health sleep lost its source and was added up across sources** — the importer summed every
  "asleep" interval of a day, whichever app or device recorded it, and stored the total as one row under
  the importer's name. A night recorded by two sources (a watch and a sleep app) therefore came out as
  both durations added together, as if one source had slept that long, and neither source's name reached
  the database, `get_metric_provenance` or the source coverage report, though steps, weight and the
  other Apple Health metrics already kept it. Sleep is now stored like those: one day total per source,
  under the `sourceName` its records carry, so the daily view picks one source's night instead of
  adding them. A record with no `sourceName` is still stamped with the importer's name (no device is
  invented), a day total keeps the noon day-level timestamp, and an interval that ends before it starts
  is skipped like any other invalid record rather than subtracted from the day. Re-importing the same
  export changes nothing; re-importing over a database imported earlier replaces the old summed row in
  place. No migration is needed.
- **`quantified-self-backup restore` accepted any SQLite file with a table named `measurements` or
  `daily_metrics`** — the check only looked for the table names, so an unrelated database (or a damaged
  export) with such a table passed validation, replaced the current database (which was moved aside) and
  left a file the server could not open (`no such column: metric`). The backup's `measurements` table must
  now have `timestamp`, `metric` and `value`, and `daily_metrics` a `date` column, which every schema
  version has had, so older backups are still accepted. A rejected backup changes nothing.
- **Retrying an import that failed after its rows were committed left `daily_metrics` behind** — an import
  commits its measurements and then rebuilds the daily projection in a separate transaction. If the
  rebuild failed (the run is recorded as `failed`), re-running the same import found every row already
  stored, wrote nothing, skipped the rebuild and was recorded as `succeeded` with `0 added`, while the
  new days stayed missing from `daily_metrics` and `db_invariant.verify()` reported a mismatch. An
  import with nothing to write now repairs the projection when `verify()` finds a mismatch. No rows are
  duplicated or rewritten, and an import that wrote nothing on a consistent database is unchanged.
- **Weight and workout data wrongly reported `STALE` after 2 days** — `data_health` judged every metric
  against the 2-day daily-metric limit, so a weigh-in or workout from last week made the result `STALE`
  (and, in `get_baseline`, added a `latest_observation_older_than_threshold` reason), while
  `get_data_status` and the source-coverage matrix already treat `weight_kg` and `workout_minutes` as
  episodic and current for 30 days. Results for those metrics now use the same 30-day limit. Daily
  metrics keep the 2-day limit, and gaps are still reported.
- **`log_measurement` day-shift with a UTC offset** — a timestamp written with a numeric offset (for example
  `2026-03-02T23:30:00-08:00`) was stored as given, and `daily_metrics` buckets days with SQLite `date(timestamp)`,
  which converts it to UTC first, so an evening reading was filed under the next day (the same bug the Apple Health
  import had). The offset is now dropped before storing, so the reading belongs to the day written in the
  timestamp, like every other timestamp in `measurements`. `Z` and naive timestamps are stored exactly as before,
  and an out-of-range offset is still rejected. Readings already logged with an offset keep their stored timestamp
  and their UTC day; nothing is migrated or recomputed.

## [0.5.0] - 2026-10-22

### Added

- **WHOOP import (`--source whoop`).** Reads JSON saved from the WHOOP Developer API v2 (a JSON array of
  records, or one `{"records": [...]}` response): sleep (`sleep_hours`, asleep time only), recovery
  (`resting_heart_rate`, `hrv_ms` as an RMSSD) and workouts (`workout_minutes`). Every value is kept as its
  own observation with the source `WHOOP`, local days come from each record's `timezone_offset`, repeated
  records import once, and a bad record is skipped and reported without stopping the rest. Written against
  WHOOP's documented v2 sample responses and tested on synthetic data only; the WHOOP app's CSV export is
  not supported. See `docs/importing.md` for the exact rules and what is left out.
- **Consistent backups and safe restores (`quantified-self-backup`).** Copying `health.db` is not a backup:
  the database runs in WAL mode, so with anything holding it open a copy of the file alone can be empty or
  miss recent writes. `quantified-self-backup create FILE` uses SQLite's online-backup API for a consistent
  single-file snapshot, integrity-checks it, owner-only permissions, and never overwrites an existing file.
  `quantified-self-backup restore FILE` validates the backup first (integrity, health database, schema not
  newer than this release), stages and re-checks a copy, refuses while another program has the database open,
  and moves the current database aside as `<name>.pre-restore-<time>` instead of deleting it. It is a
  command-line tool only, not an MCP tool.
- **Canonical ingestion contract (`ingest.py`).** The one shape every source adapter's observations
  must take: metric, naive local timestamp, value, canonical unit, source, source record id, original
  timezone and quality, with a strict validator that normalises known unit spellings (`count/min` to
  `bpm`), rejects timestamps with a UTC offset, values outside the registry bounds, units that need a
  conversion, and unknown fields, and drops repeated record ids. A bad record is rejected on its own
  with a reason and the rest of a batch still loads. Nothing uses it yet: adapters are moved onto it in
  following changes.
- **Source coverage matrix.** `python -m source_coverage` (or `--json`) measures what the database
  actually holds, per importer, source and metric: first and latest day, days covered, gaps, freshness,
  the status of the import that produced it, provenance (units, source types, measurement counts) and
  how many days analytics resolved to each source. Each entry is classified green, yellow or red with
  its reasons listed, and a per-domain view (sleep, HRV, heart rate, activity, body measurements,
  workouts) states explicitly that readiness, training load and routes are not modelled. Metrics in
  `HEALTH_PRIVATE_FIELDS` are left out. HRV recorded as SDNN (Apple Health) and as RMSSD (Health
  Connect) under one metric is flagged as `mixed_statistics`. Read-only; no new MCP tool.
- **Incremental imports with an audit trail.** Re-importing a source no longer deletes and rewrites
  everything: each (metric, day) is compared with what the importer already stored, unchanged days are left
  exactly as they were (ids and `imported_at` keep recording when they were first imported), and only new
  or changed days are written. Each `imports` row now records `records_seen`, `records_added`,
  `records_updated`, `records_unchanged` and `records_removed` (days dropped by `--replace`), plus the
  dataset coverage before and after, and `get_import_status` returns them. `quantified-self-init-db` prints
  the same counts. Schema migration 9 adds the columns to databases that already have the table.
- **Import history and data freshness.** Every `quantified-self-init-db` run now
  records an `imports` row (importer, source file name and SHA-256, status
  `running` / `succeeded` / `failed`, rows loaded and skipped, measurements
  written, error). Two read-only MCP tools expose it: `get_data_status` reports
  whether the database is `CURRENT`, `STALE`, `INCOMPLETE`, `NO_DATA` or
  `IMPORT_FAILED` (latest data date, coverage, gaps, last successful import,
  suggested action), and `get_import_status` lists recent import runs.
  Metrics in `HEALTH_PRIVATE_FIELDS` are ignored when computing coverage.
- **`data_health` on every analytics tool.** A single
  data-quality state for the window behind the answer: `VALID`,
  `VALID_WITH_GAPS`, `INSUFFICIENT_DATA`, `STALE` or `IMPORT_INCOMPLETE`, with
  every applicable reason, the latest observation and its age, the covered
  period, gaps, observation count and the last import. It combines the window's
  existing evidence with the import history and dataset status, and is
  separate from `claim` (which is unchanged). Results that rest on several
  windows (period comparisons, correlations, recent changes, explanations)
  report the weakest window and list every window's reasons.
- **Agent-loop eval (`eval/agent`, Phase 1).** A real model, the real MCP
  server and real tool results in a multi-turn loop, scored per layer (routing,
  arguments, execution) with replayable traces, deterministic fixtures defined
  relative to today, and a tool coverage matrix built from the live tool list
  (`python -m eval.agent --coverage --strict`). The harness itself is covered
  by offline tests that need no API key. Interpretation and final-answer
  scoring are not built yet and are reported as not scored.

### Changed

- **The evidence registry now describes what is actually evaluated** — `trend`,
  `window_comparison`, `correlation` and `anomaly` list only the dimensions that
  have evaluators (sample and temporal, plus missingness for the first three),
  like `baseline`. Previously they also listed robustness, practical,
  provenance and measurement_validity, which no evaluator produced, so every
  claim resolved those as `not_assessed` and could never exceed `suggestive`.
  Nothing is tolerated to make that go away: those four analyses now carry an
  explicit `max_tier: suggestive` ceiling whose factor, `practical_not_evaluated`,
  is added to `claim.decision.must_state` (a statistically detectable but trivial
  effect cannot be called `supported` while practical significance is unchecked).
  `claim.profile.dimensions` for those analyses no longer contains the
  `not_assessed` robustness/practical/provenance entries, and
  `robustness_not_assessed`, `practical_not_assessed` and
  `provenance_not_assessed` no longer appear in `must_state`. A parity test now
  fails if a registry dimension has no evaluator or an evaluator's output is not
  in the registry.

### Fixed

- **A mistyped or unsupported metric is no longer reported as "no data".** `read_measurements` and
  `get_metric_provenance` answered a name nothing is stored under (for example `sleep` instead of
  `sleep_hours`) with a successful empty result, so a client would tell the user they had no such data.
  They now return the same `[invalid_metric]` error `log_measurement` already used, listing the supported
  metrics and suggesting the closest one. A supported metric with no readings in the window still returns
  an empty result, and a metric that has stored readings stays readable even if its aggregation rule was
  removed.
- **The HTTP transport no longer listens on every network interface.** Setting `PORT` (the cloud-deploy
  mode) used to bind `0.0.0.0` with no authentication, so anyone who could reach the machine could call
  every tool, including the ones that write, clear and export data. It now binds loopback (FastMCP's
  default). A deployment that must be reached from outside, such as a container behind a platform
  router, now has to opt in with `FASTMCP_HOST=0.0.0.0`; that is still allowed but logs a warning that
  nothing authenticates callers. Stdio use (no `PORT`) is unchanged.
- **`read_measurements` and `read_workout_sessions` validate their inputs.** A start/end that was not a
  real `YYYY-MM-DD` date (`last week`, `2026-3-5`), a window ending before it starts, or a `limit`
  outside 1-1000 used to return a successful empty list (or, for `limit=-1` and an unparseable
  `end_date`, an unbounded one), which reads as "no data". They now return the same structured
  `[invalid_range]` error as `read_health_data`. ISO timestamps are still accepted as bounds by
  `read_measurements`; empty strings still mean "not given".

- **Re-importing changed days no longer scans the whole metric once per day.** Replacing a changed
  (metric, day) deleted the importer's old rows with a filter no index could serve, so each changed
  day read every row of that metric. The delete now seeks the day through the existing
  `(metric, timestamp)` index and keeps the original filter as an exact check, so the same rows are
  deleted. On a 1M-row database with 5% of days changed, the re-import went from about 83s to
  about 24s (measured with a throwaway benchmark, not part of the repo).

- **A failed import is now visible to `get_data_status` and `get_import_status` even when it fails
  while reading the file.** Only failures after parsing were recorded in `imports`, so a truncated or
  unreadable export left no trace and the status stayed `CURRENT`. A read failure is now recorded as a
  failed run (status `IMPORT_FAILED`, action `rerun_import`). The recorded reason is the error class
  plus its file position for XML/JSON/CSV/encoding errors and the OS reason for I/O errors; a file the
  importer rejects with its own message (e.g. a CSV with no date column) is recorded as rejected, and any
  other error by class name only, so a record value or the file's full path never reaches the
  model. The importer still raises exactly as before.

- **Analytics no longer present a source change as a health change.** `daily_metrics` keeps one source
  per (metric, day), but a baseline, trend, anomaly scan, comparison or correlation read it as one
  anonymous series, so a device switch inside a window, a different device in each compared window,
  or two devices disagreeing with no `source_priority` all came back `data_health: VALID`. They now
  report the new status `MIXED_SOURCES` with the reasons `source_changed_within_window`,
  `source_changed_between_windows` or `unranked_source_conflict_in_window`. A day settled by an
  explicit `source_priority` entry is a documented rule and is not flagged. The numbers themselves
  are unchanged.
- **Wheel packaging and Dockerfile runtime dependencies.** The build wheel include list in
  `pyproject.toml` and `COPY` in `Dockerfile` previously omitted `tools/`, `db/`, `data_health.py`,
  `errors.py`, `privacy.py`, `schemas.py`, and `source_coverage.py`, causing `ModuleNotFoundError`
  on package installs or container runs. All modules and database schema files are now included.
- **GitHub Actions action versions.** Updated `.github/workflows/ci.yml` and `publish.yml` from
  invalid `@v7` actions to official `actions/checkout@v4` and `actions/setup-python@v5`.
- **Imports from different importers are no longer summed together.** Day totals an importer wrote
  without a source (CSV, Health Connect, and Apple Health's sleep and other daily rows) all fell into one
  unattributed group in the daily projection, so importing the same period through two paths doubled
  sum metrics such as steps and sleep, and reported the day as a single source. An import now stamps
  such rows with the importer's name as `source`, so the projection resolves between importers with
  `source_priority` (or its documented fallback) and `resolution` says so. Schema migration 10 stamps
  existing imported rows the same way and rebuilds `daily_metrics`, which corrects days that were
  double-counted: those daily values will change. Manual measurements keep no source.
- **Apple Health raw observations are now stored in the metric's canonical unit
  and validated per reading.** `daily_metrics` is projected from `measurements`,
  but the Apple Health adapter wrote raw readings in the device's own unit under
  the canonical metric name: a 154 lb weight became `weight_kg = 154` and
  `water_ml` was summed in litres. It also never bounds-checked raw readings, and
  a day reported as "Skipping date ..." for an out-of-bounds total was imported
  anyway. Pound and litre readings are now converted before storage (the stored
  `unit` is `kg` / `ml`), readings in other weight or volume units (stones, fluid
  ounces) are skipped and counted instead of being read as kg / ml, out-of-bounds
  readings are skipped, and a skipped day imports none of its raw rows.
- **NaN / infinity no longer crash an import or reach an aggregate.** Apple
  Health, Health Connect and CSV imports now skip and report non-finite values
  like any other bad record (previously `int(round(nan))` / `int(inf)` aborted
  the whole import with a traceback). A rejected Health Connect reading also no
  longer leaves an empty per-day bucket behind.

## [0.4.0] - 2026-09-29

### Added

- **Baseline evidence claim** — `get_baseline` now runs through the same
  pipeline as the other analyses (registry policy -> `assess_baseline` ->
  `EvidenceProfile` -> `ClaimDecision`) and returns it in a new canonical
  `claim` envelope (`evidence` / `profile` / `decision`). The `baseline`
  registry entry lists only dimensions that have evaluators (sample,
  temporal, missingness) and reuses the anomaly baseline-length policy
  (`min_baseline_days: 28`). The top-level `evidence` field is deprecated in
  favor of `claim.evidence` and stays identical for one release.
- **Multi-metric `coverage` on `read_health_data`** — per-metric
  coverage percentages plus an overall `coverage_percent`/`confidence`
  for the whole date range, computed by the new
  `evidence.build_coverage_summary`, so a broad "what's my health
  data look like" read carries the same evidence signal the
  single-metric analytics tools already did.
- **`evidence` on every `get_recent_changes` change note** — each
  shift/anomaly/trend entry now carries its own coverage over the
  window it was computed from, closing the one analytics tool that
  previously reported findings with no coverage signal at all.
- Tool docstrings for `get_baseline`, `detect_metric_anomalies`,
  `calculate_metric_trend`, `compare_metric_periods`,
  `find_metric_correlation`, `get_recent_changes`, and
  `explain_metric_change` now explicitly instruct the calling model to
  fold `confidence`/`coverage_ratio` into how it phrases a result,
  rather than just returning the numbers alongside it.
- **`workout_sessions` table (schema v6)** — one row per workout instead
  of a single daily `workout_minutes` total: `activity_type`,
  `start_time`, `duration_minutes`, `intensity` (low/moderate/high),
  `avg_heart_rate`, `max_heart_rate`, `source`, `notes`. New
  `log_workout_session` / `read_workout_sessions` tools, and
  `explain_metric_change` now attaches the day's sessions (and a
  narrative fact per session) when explaining `workout_minutes`.

### Changed

- **`daily_metrics` no longer blends devices** (schema v8). The projection used
  to aggregate every measurement for a (metric, day), so two devices recording
  the same walk summed to 19,500 steps from 10,000 + 9,500, two sleep trackers
  to 14.5 h, and a manual `log_daily_metric` total or a CSV day total stacked
  on top of an Apple Health import. It now aggregates one source's observations
  per (metric, day): the highest-ranked present source in the new
  `source_priority` table (manual `daily-log` entries rank first by default);
  with none ranked, the source that observed the most distinct hours of the
  day, then the one with the latest observation, then source name. New
  `daily_metrics` columns `resolved_source`, `source_count` and `resolution`
  (`single` / `priority` / `fallback`) record how each value was chosen.
  Existing databases are migrated and rebuilt on next start, so historical
  multi-source days change to the single-source value. `db.invariant
  .set_source_priority()` edits the lists and re-projects in the same
  transaction; `verify()` flags a projection left stale by a direct edit.
  The `aggregate_measurements` preview's default fallback now matches the
  projection instead of using `imported_at`.
- An expression index on `measurements (metric, date(timestamp), source)`
  makes the projection's per-day lookups indexed: repairing 120k measurements
  drops from ~22 s to ~0.1 s.

### Removed

- **BREAKING: deprecated flat claim fields removed from the output schemas** —
  `evidence_profile` and `claim_decision` are gone from `detect_metric_anomalies`,
  `calculate_metric_trend`, `compare_metric_periods`, `find_metric_correlation`,
  every `get_recent_changes` note and every `explain_metric_change` correlated
  metric, and `explain_metric_change` also drops `trend_evidence_profile` and
  `trend_claim_decision`. They were exact copies of `claim.profile` /
  `claim.decision` (`headline_claim.*` / `trend_claim.*` on
  `explain_metric_change`), so nothing is lost: read the canonical `claim`
  envelope instead. Clients that read the flat fields must switch before
  upgrading. The separate deprecations of `evidence`, `evidence_a` /
  `evidence_b` and `period_a_evidence` / `period_b_evidence` are unchanged.

### Fixed

- **Claims now reflect the limits of the statistic actually reported** —
  anomaly detection returns `[]` when MAD is zero (a flat series with one
  extreme value, or a majority of identical readings), which previously read
  as "nothing unusual happened"; the anomaly sample dimension now blocks with
  `baseline_mad_zero`. A correlation over a constant series (r undefined) now
  blocks with `zero_variance`. `calculate_trend` on points that all share one
  calendar day reports `insufficient_data` instead of `flat`.
  `explain_metric_change` now assesses the 90-day baseline it reports
  (`baseline_claim`) and includes it in `overall_decision`.
- **Apple Health import day-shift bug** — `adapt_apple_health`'s
  `raw_measurements` kept each record's original UTC offset (e.g.
  `"...T23:30:00-08:00"`), but `db/aggregation.py` buckets `daily_metrics`
  with plain SQLite `date(timestamp)`, which normalizes an offset-aware
  timestamp to UTC before taking the date. A record from the evening or
  night in any non-UTC timezone was silently stored under the *next* UTC
  calendar day — disagreeing with both the adapter's own `rows`/`--report`
  output and with what the source device showed, and feeding every
  downstream analytics/evidence tool the wrong day. `raw_measurements`
  timestamps are now stored as naive local wall-clock time (tzinfo
  stripped), matching the convention every other timestamp in
  `measurements` already follows.
- **Explicit `destructiveHint` on every tool** — ten tools omitted it, so
  MCP clients fell back to the spec default (`true`). All 18 tools now
  set all four annotation hints explicitly.
- **`export_health_data_csv` annotations** — it writes a CSV to disk, so
  it is now `readOnlyHint=False` (was `True`) and `idempotentHint=True`
  (was `False`; the filename is deterministic per date range, so repeat
  calls rewrite the same file rather than adding new ones). It also
  overwrites an existing export for the same range, so it is now
  `destructiveHint=True`.
- **`log_daily_metric` is `destructiveHint=True`** — it replaces the
  previously logged value for that metric and day (the old daily-log
  measurement row is deleted and a new one inserted), so it is an
  overwrite, not an additive write. Still idempotent.
- **Exact annotation regression test** — `test_tool_annotations_complete`
  compares the serialized `list_tools()` annotations of all 18 tools
  against an explicit expected matrix, so a missing hint, a wrong value,
  or an added/removed tool fails CI.

## [0.3.0] - 2026-09-13

### Added
- **Provenance columns on `measurements` (schema v4)** — `importer` (which
  import path wrote the row, e.g. `"apple-health"`) and `imported_at`
  (when that import ran), alongside the existing `source`/`source_type`.
- **Apple Health import now records raw, source-tagged measurements** —
  each `sourceName` (e.g. "Ben's Apple Watch") is preserved per
  observation in `measurements`, not just blended into the daily
  aggregate. CSV import doesn't have a per-record source, so it still
  only writes `daily_metrics` as before.
- **`get_metric_provenance` tool** — breaks a metric's readings for a
  day down by source and flags a `conflict` when two sources disagree
  by more than a small tolerance, instead of silently averaging
  different devices together.
- **`resolve_source_conflicts` / `source_priority`** — `aggregate_measurements`
  now takes an optional ordered source list so a multi-source day
  aggregates from one chosen device rather than blending readings from
  different sources; without a priority, falls back to whichever source
  was imported most recently.
- **`measurements` table (schema v3)** — a raw, source-level layer under
  `daily_metrics`: one row per observation (`timestamp`, `metric`,
  `value`, `unit`, `source`, `source_type`), instead of one row per day.
  Lets a day hold several readings of the same metric (multiple
  workouts, repeated wearable samples) with enough context to explain a
  value, not just report it.
- **`log_measurement` / `read_measurements` / `aggregate_measurements`
  tools** — record a raw observation, read raw rows back with
  metric/date/source filters, and roll a day's raw measurements into its
  `daily_metrics` row (`logic.MEASUREMENT_AGGREGATION` decides sum vs.
  average vs. latest per metric) so existing analytics tools pick them
  up unchanged.

### Fixed
- **Every tool's "Privacy note" cloud-model warning was silently never
  reaching any real MCP client.** FastMCP derives a tool's client-facing
  `description` from its docstring via `inspect.getdoc()` + Griffe, which
  (a) dedents the docstring before parsing, so the warning's own 4-space
  indentation (copied from the source file's indentation) meant it could
  never substring-match a plain, undedented comparison string, and (b)
  only keeps the *leading* text block before `Args:` — a paragraph placed
  after `Returns:`, as every tool here had it, is parsed but then
  dropped, never making it into `description` at all. The existing test
  (`test_every_tool_carries_the_cloud_model_warning`) didn't catch this
  because it checked each function's raw Python `__doc__` rather than
  what `list_tools()` actually returns over the protocol — those two
  things are not the same, and diverged silently. Fixed by moving the
  warning to right after each tool's opening summary (before `Args:`)
  and rewriting `CLOUD_MODEL_WARNING` without the indentation that
  never survives dedenting. The test itself now asserts against
  `mcp.list_tools()`'s real `description` field, and discovers tools
  automatically instead of checking a hand-maintained tuple that had
  already silently missed several tools added after it was written.
  Verified against an actual `fastmcp.Client` round-trip, not just the
  server-side object, before and after.

### Added
- New `export_health_data_csv` tool: writes a date range of health
  metrics to a CSV file on disk (next to the database) and returns only
  the file's path and a row count, rather than the row values
  themselves — so exporting a long history doesn't have to pass through
  a cloud LLM's context. Respects `HEALTH_PRIVATE_FIELDS` the same way
  `read_health_data` does.
- Layer 2/3 analytics tools: `get_metric_history`, `get_baseline`,
  `detect_metric_anomalies`, `calculate_metric_trend`,
  `compare_metric_periods`, `find_metric_correlation`, `get_recent_changes`,
  and `explain_metric_change` — see README.md's "MCP Tools" section. The
  underlying statistics (baseline, MAD-based anomaly detection, linear
  trend, period comparison, lagged Pearson correlation) live in the new,
  framework-free `analytics.py`, mirroring how logic.py separates
  MCP-independent logic from server.py's tool wiring. Every new tool
  refuses a metric listed in `HEALTH_PRIVATE_FIELDS` outright, the same
  guardrail `read_health_data` already applies, rather than merely
  redacting a value after computing something from it. `analytics.py` is
  now listed in `[tool.hatch.build.targets.wheel]`'s `include` so a
  `pip install` gets it too (the same class of bug the CI wheel-import
  check below already exists to catch).
- `tests/test_analytics.py`: unit tests for every function in
  `analytics.py`.
- `tests/test_mcp_client_integration.py`: integration tests for the new
  tools through the actual MCP client, plus a private-metric rejection
  test.
- `tests/test_logic.py`: real multi-threaded concurrency tests that hold
  a write lock on one connection while a second writes, and that fire
  several concurrent upserts at once — exercising WAL mode and
  `busy_timeout` under actual contention instead of only checking their
  pragma values.

### Changed
- CI's "Verify wheel contains all required modules" step now imports
  `analytics` explicitly alongside the existing modules.

## [0.2.0] - 2026-09-06

### Fixed
- `server.py` and `init_db.py` no longer default to storing `health.db`
  inside the installed package's own directory on a system-wide `pip
  install` (usually not writable). Both now detect whether `data/` next
  to the source is writable and fall back automatically to a per-user
  data directory (e.g. `~/.local/share/quantified-self-mcp` on Linux) —
  see `logic.default_data_dir`. `HEALTH_DB_PATH` and `--db-path` still
  override this either way.
- `init_db.py` now only requires a `date` column in a CSV's header — it
  previously also required `steps`, `sleep_hours`, and `resting_heart_rate`
  to be present, which broke the documented "add one column later"
  incremental-update workflow (e.g. a follow-up CSV with just
  `date,weight_kg`) with a `SystemExit`.
- CI now builds the actual package (`python -m build`) and imports it from
  the built wheel, so a release missing a required module — as has
  happened twice before with `logic.py` — fails CI instead of reaching
  PyPI.

### Added
- `init_db.py` now supports a `--db-path` flag and reads the
  `HEALTH_DB_PATH` environment variable (matching `server.py`), so a
  `pip install`-ed copy can be pointed at a writable location instead of
  defaulting to somewhere inside the installed package.
- `tests/test_init_db.py`: unit tests for CSV parsing, row-skip handling,
  `--replace`, and the CLI — previously only exercised end-to-end by one
  happy-path CSV in CI, with no pytest coverage.

### Documentation
- README now documents installing from PyPI (`pip install
  quantified-self-mcp`) and configuring Claude Desktop for a pip install,
  alongside the existing source-checkout instructions.

## [0.1.0] - 2026-09-02

First published release ([PyPI](https://pypi.org/project/quantified-self-mcp/0.1.0/)).

- MCP server exposing local health data (steps, sleep, resting heart
  rate, weight, workout minutes, mood, water intake) to an LLM via
  FastMCP, backed by a local SQLite database.
- `read_health_data` and `log_daily_metric` / `clear_metric` tools, with
  range validation on logged values.
- `init_db.py` CSV importer with upsert-by-date semantics.
- WAL mode and a busy timeout on all SQLite connections, to reduce
  "database is locked" errors during concurrent access.
- `fastmcp.json` for one-command installs into Claude Desktop and other
  MCP clients.
- Automatic schema migration, so upgrading never requires deleting an
  existing database.
- Project narrowed from an original health-and-finance scope to
  health-only, to keep the initial release focused (finance tracking
  remains in git history for later).
