<div align="center">

# Quantified Self MCP

**Evidence-aware AI access to your personal health data — local storage, deterministic analytics, and claim-tier caveats so an AI agent can't present weak or incomplete data as a strong conclusion.**

A local-first Model Context Protocol (MCP) server for personal health exports (Apple Health, Health Auto Export, HealthSave, Garmin, Fitbit, Oura, Health Connect, Google Fit, WHOOP v2 JSON, OpenHoop, and CSV). Every analytical result carries source provenance, coverage/gap checks, and a `ClaimEvidence` tier — not just a number. Keep storage and math on your machine, use **LM Studio / Ollama** for local inference or connect **Claude Desktop / Cursor / Windsurf** with field-level redaction.

**New in 0.12: [live auto-sync](#live-auto-sync).** Pull your Oura data and receive Apple Health pushes from your phone with no manual exports, on a launchd/systemd schedule. Tokens stay in your OS keychain and data stays in your local SQLite.

<!-- mcp-name: io.github.Thecimal/quantified-self-mcp -->

<p align="center">
  <a href="https://github.com/Thecimal/quantified-self-mcp/actions/workflows/ci.yml"><img src="https://github.com/Thecimal/quantified-self-mcp/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/Thecimal/quantified-self-mcp/actions/workflows/codeql.yml"><img src="https://github.com/Thecimal/quantified-self-mcp/actions/workflows/codeql.yml/badge.svg" alt="CodeQL"></a>
  <a href="https://pypi.org/project/quantified-self-mcp/"><img src="https://img.shields.io/pypi/v/quantified-self-mcp.svg" alt="PyPI"></a>
  <a href="https://pypi.org/project/quantified-self-mcp/"><img src="https://img.shields.io/pypi/pyversions/quantified-self-mcp.svg" alt="Python Versions"></a>
  <a href="https://pypi.org/project/quantified-self-mcp/"><img src="https://img.shields.io/pypi/dm/quantified-self-mcp.svg" alt="PyPI Downloads"></a>
  <a href="https://github.com/Thecimal/quantified-self-mcp/stargazers"><img src="https://img.shields.io/github/stars/Thecimal/quantified-self-mcp?style=flat" alt="GitHub Stars"></a>
  <a href="https://github.com/Thecimal/quantified-self-mcp/blob/main/LICENSE"><img src="https://img.shields.io/github/license/Thecimal/quantified-self-mcp" alt="License"></a>
  <a href="https://glama.ai/mcp/servers/Thecimal/quantified-self-mcp"><img src="https://glama.ai/mcp/servers/Thecimal/quantified-self-mcp/badges/score.svg" alt="Glama Score"></a>
  <a href="https://m8ven.ai/mcp/thecimal-quantified-self-mcp-v6tlvp"><img src="https://m8ven.ai/badge/mcp/thecimal-quantified-self-mcp-v6tlvp" alt="M8ven Score"></a>
  <a href="https://mcpservers.org/servers/thecimal/quantified-self-mcp"><img src="https://mcpservers.org/badge.svg" alt="Listed on mcpservers.org"></a>
  <a href="https://github.com/astral-sh/ruff"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff"></a>
</p>

<p align="center">
  <a href="#-quick-start"><b>🚀 Quick Start</b></a> •
  <a href="#-why-quantified-self-mcp"><b>💡 Why This?</b></a> •
  <a href="#-data-quality-caveats--provenance"><b>🔎 Data-Quality Checks</b></a> •
  <a href="#-supported-data--integrations"><b>📊 Supported Data</b></a> •
  <a href="#live-auto-sync"><b>🔄 Live Auto-Sync</b></a> •
  <a href="https://github.com/Thecimal/quantified-self-mcp/discussions"><b>💬 Community & Discussions</b></a> •
  <a href="docs/"><b>📚 Documentation</b></a>
</p>

<img width="1200" height="420" alt="Quantified Self MCP Architecture" src="https://raw.githubusercontent.com/Thecimal/quantified-self-mcp/main/docs/assets/banner.svg" />

</div>

---

## 🚀 Quick Start

About 15 minutes, with synthetic data: no health export, no clone, no Python code to edit.

### 1. Install

With [uv](https://docs.astral.sh/uv/getting-started/installation/), which installs into an isolated environment:

```bash
uv tool install quantified-self-mcp
```

If the commands below are then "not found", run `uv tool update-shell` and open a new terminal. With pip instead
(Python 3.10+), inside a virtual environment: `pip install quantified-self-mcp`.

### 2. Create a demo database

```bash
quantified-self-init-db --demo --db-path ~/quantified-self-demo.db
```

This writes 60 days of **synthetic** data to its own file. `--demo` refuses to write into a database that holds
anything else.

### 3. Verify

```bash
quantified-self-doctor --db-path ~/quantified-self-demo.db
```

Each line is `PASS`, `WARN` or `FAIL`, with a next step. Before step 2, a missing database is an expected `WARN`.

### 4. Connect Claude Desktop

```bash
quantified-self-doctor --print-config --db-path ~/quantified-self-demo.db
```

In Claude Desktop, open **Settings → Developer → Edit Config** and paste the output. If the file already has
`mcpServers`, add only the `quantified-self` entry inside it. Quit Claude Desktop completely and reopen it.
File locations and troubleshooting: [Claude Desktop guide](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/clients/claude-desktop.md).

> Claude is a cloud model: tool results are sent to Anthropic. For local inference, see
> [other clients](#other-clients).

### 5. Ask five questions

```text
How has my sleep duration changed over the last 30 days?
```
```text
What happened to my resting heart rate during the last month?
```
```text
Which health metrics have the strongest and weakest data coverage over the last 60 days?
```
```text
What patterns exist between my sleep duration and workout minutes?
```
```text
Which changes in the last 14 days are statistically supported, and which are only suggestive?
```

[Getting started](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/getting-started.md) shows what each answer should contain and what it should not claim.

### Before trusting an answer

- **Demo data is synthetic.** It says nothing about your health.
- **Missing observations can bias trends.** Check coverage and gaps before believing a change.
- **Correlation does not establish causation.**
- **Insufficient evidence is not evidence of no change.**
- **HRV statistics differ.** SDNN and RMSSD are not interchangeable, and an unknown algorithm stays unknown.
- **Coverage varies** by device and importer; most importers are tested only against synthetic fixtures.
- **This is not a medical tool** and does not replace a clinician's interpretation.
- **The model can misread results.** Where its narrative and the tool output disagree, go by the tool output.

See also [known limitations](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/limitations.md).

### Your own data

Use a new database file, not the demo one, then point the configuration at it:

```bash
quantified-self-init-db export.zip --db-path ~/quantified-self.db   # Apple Health
quantified-self-doctor --print-config --db-path ~/quantified-self.db
```

Other sources (Health Auto Export, HealthSave, Garmin, Fitbit, Oura, Health Connect, Google Fit, WHOOP, OpenHoop, CSV):
[import guide](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/importing.md).

> **Important:** **Upgrading to 0.12?** The database migrates to schema version 12 on first start. An unknown name in `HEALTH_PRIVATE_FIELDS` now stops the server instead of leaving that metric exposed. The HTTP transport refuses requests whose `Host` or `Origin` isn't trusted and, after 0.13.0, needs `--transport http` and a bearer token; see [Optional HTTP Transport](#optional-http-transport) (stdio is unaffected). **Coming from 0.10.x?** 0.11.0 records which measurement algorithm (SDNN or RMSSD) each HRV value is, and marks HRV you imported earlier as `unknown`; re-run the import for each HRV source. Fitbit users: re-import once on 0.11.1 or later to fix nights that were counted twice.

### Other clients

* **Cursor:** paste the same JSON into `.cursor/mcp.json` ([Cursor guide](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/clients/cursor.md)).
* **Windsurf:** paste it into `mcp_config.json`.
* **LM Studio (local model):** paste it into `mcp.json` ([LM Studio guide](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/clients/lm-studio.md)).
* **Ollama + Open WebUI (local model):** bridge with `mcpo` ([Open WebUI guide](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/clients/open-webui.md)).
* **More:** [Android Health Connect](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/clients/android-health-connect.md) · [automated Apple Health sync](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/apple-health-auto-sync.md)

---

## 💡 Why Quantified Self MCP?

Most health apps either trap your data in a closed cloud dashboard or feed raw numbers blindly into an LLM. Quantified Self MCP provides a **trustworthy, analytical bridge**:

| Feature | Standard Health Dashboards | Naive LLM Prompts | Quantified Self MCP |
| :--- | :---: | :---: | :---: |
| **Data Ownership** | ❌ Locked in Cloud | ⚠️ Raw exports pasted to cloud | ✅ **Local SQLite (`health.db`)** |
| **Privacy Redaction** | ❌ All or nothing | ❌ Raw data dumped | ✅ **Granular Field Exclusion** |
| **Data-Quality Checks** | ⚠️ Uncalibrated percentages | ❌ Hallucinated correlations | ✅ **Sample, Gap & Source Caveats** |
| **Provenance Tracking** | ❌ Opaque | ❌ None | ✅ **Per-device origin resolution** |
| **Atomic Snapshots** | ⚠️ Manual exports | ❌ None | ✅ **WAL-safe backup/restore** |

### 🔒 Local Storage vs. Where Inference Runs
Your database and MCP server run locally in SQLite with no proprietary health cloud. The MCP server makes no network calls and sends no telemetry (optional local call logging is off unless you set `QS_TOOL_TELEMETRY_PATH`). The only outbound requests this project makes come from the optional `quantified-self-sync` CLI: `connect oura` and `sync` contact Oura's API when you run or schedule them (see [Live Auto-Sync](#live-auto-sync)). The FastMCP framework it runs on may check PyPI for a newer FastMCP release at start-up; set `FASTMCP_CHECK_FOR_UPDATES=off` to disable that. **Local storage is not local inference:** if you connect a cloud assistant (like Claude Desktop or Cursor), the JSON returned by tool calls goes to that LLM provider. For end-to-end local privacy, pair the server with a local model via **LM Studio** or **Ollama**.

You can also redact specific sensitive metrics from being exposed to any AI client:
```bash
export HEALTH_PRIVATE_FIELDS=weight_kg,mood
```
*Private field values remain stored in SQLite (in plaintext) for your own records, and are withheld from tool results and analytics. This is a filter on what tools return, not a security boundary: some metadata about private entries (for example when they were logged) can still be visible to a connected client, an unknown or misspelled field name (names are case-sensitive and comma-separated) stops the server at start-up with an error listing the valid names instead of silently leaving that metric exposed, and the write tools can still change private metrics. See [SECURITY.md](https://github.com/Thecimal/quantified-self-mcp/blob/main/SECURITY.md).*

**Encryption at rest is optional and off by default.** `health.db` is an ordinary SQLite file unless you set `HEALTH_DB_PASSPHRASE` and install the optional SQLCipher package (`pip install quantified-self-mcp[encryption]`); then the database, its write-ahead log and `quantified-self-backup` files are encrypted. CSV files from `export_health_data_csv` are never encrypted. Full-disk encryption is the recommended baseline either way.

---

## 🔎 Data-Quality Caveats & Provenance

When an AI summarizes your personal health logs, **a percentage without coverage context is easy to misread**.

If an LLM sees a 24% drop in HRV, did it come from 30 continuous days of wearable data, or 14 sparse readings with a 5-day gap or a mid-month device switch?

Quantified Self MCP runs deterministic N=1 data-quality checks in Python (`qs_evidence/registry.yaml`) alongside every analytical result:

```text
Analysis Result
     ↓
claim: ClaimEvidence
     ├── evidence   → Raw coverage observed (days logged, max gap, freshness)
     ├── profile    → Dimension checks (sample size, temporal spread, missingness, practical significance, provenance)
     └── decision   → Claim tier + mandatory caveats (must_state):
                      [ insufficient | suggestive | detectable_not_meaningful | supported ]
```

### Example: Naive vs. Caveated AI Response

<img width="1200" height="400" alt="Naive LLM vs Quantified Self MCP ClaimEvidence Output" src="https://raw.githubusercontent.com/Thecimal/quantified-self-mcp/main/docs/assets/demo.svg" />

* **Without Caveats (Naive LLM)**:
  > *"Your HRV dropped 24% over the last month. You may be overtraining."*

* **With Quantified Self MCP Caveats**:
  > *"Your HRV decreased 24% over the last 30 days — though HRV was logged on 71% of days with a 5-day gap, so this is capped at `suggestive` rather than `supported`. (Source: Apple Watch)."*

### HRV: SDNN and RMSSD are never mixed

HRV is always in milliseconds, but providers report different statistics: Apple Health records **SDNN**; WHOOP, Oura and Health Connect's RMSSD record report **RMSSD**. They aren't interchangeable and there is no reliable conversion, so no normalization is attempted. Every HRV value records the algorithm its provider field states (`sdnn`, `rmssd` or `unknown`), and a baseline, trend, anomaly scan, comparison or correlation over a range that mixes them is refused with `incompatible_statistics` rather than computed. A switch from an Apple Watch to an Oura ring therefore can't show up as a "change" in your HRV. See [HRV measurement algorithm](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/importing.md#hrv-measurement-algorithm).

> **Note:** The cutoffs in [`qs_evidence/registry.yaml`](https://github.com/Thecimal/quantified-self-mcp/blob/main/qs_evidence/registry.yaml) are conservative engineering heuristics (not clinical criteria). Trends and period comparisons can reach `supported` only if the change is also large enough to matter for that metric, not merely detectable. Correlations and anomalies still cap at `suggestive` (`practical_not_evaluated`). See [Evidence Thresholds & Claim Tiers](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/tools.md#evidence-thresholds--claim-tiers) for the exact numbers.

---

## 📊 Supported Data & Integrations

Quantified Self MCP ships with 20 specialized tools spanning raw measurements, longitudinal statistics, and data health:

```text
                  AI Agent (Claude / Cursor / LM Studio)
                                   │
                              MCP Protocol
                                   │
                                   ▼
          ┌──────────────────────────────────────────────────┐
          │               Quantified Self MCP                │
          │                                                  │
          │  • Data Access         • Longitudinal Analytics  │
          │  • Workout Tracking    • ClaimEvidence Engine    │
          │  • Provenance Resolver • Data Freshness/Health   │
          └────────────────────────┬─────────────────────────┘
                                   │
                                   ▼
                         Local SQLite (health.db)
```

### Importer Support & Validation Status

**Implementation does not imply real-world validation.** Validation status is tracked separately across four levels:

- **Implemented:** Importer exists in the codebase.
- **Fixture-tested:** Automated tests cover synthetic or vendor-documentation sample data in `sample_data/`.
- **Real-export-tested:** Tested against an actual device/account export.
- **Independently validated:** Compatibility independently verified by an external tester.

Currently, only the Fitbit JSON importer has been checked against real exports ([real-data tests](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/fixtures.md#real-data-tests)); every other importer is fixture-tested only, and Garmin binary `.fit` files are not currently supported. If you have a real export, an [Import check](https://github.com/Thecimal/quantified-self-mcp/issues/new?template=import_report.yml) (counts only, never your health values) helps close that gap; see the [adapter validation guide](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/adapter-validation.md):

| Integration | Import format | Validation status | Notes |
| :--- | :--- | :--- | :--- |
| **Apple Health** | `.zip` / `export.xml` | 🧪 Synthetic/fixture-tested | Stream-parsed via `iterparse`; tests use a generated `export.xml`, not a real device export |
| **Health Auto Export** | JSON file, or pushed live to `quantified-self-sync listen` | 🧪 Synthetic/fixture-tested | Tested against `sample_data/health_auto_export_sample.json`, as a file and through the webhook receiver |
| **HealthSave** | CSV / JSON | 🧪 Synthetic/fixture-tested | Tested against `sample_data/healthsave_sample.csv`; free exports cover up to 7 days at a time, longer ranges need its one-time Pro purchase |
| **Garmin Connect** | GDPR JSON / CSV | 🧪 Synthetic/fixture-tested | Tested against `sample_data/garmin_sample.json`; binary `.fit` not parsed; HRV from `hrvValue` / `lastNightAvg` is stored as `unknown` (the export doesn't say which statistic it is); real-account validation wanted (see Contributing) |
| **Fitbit** | Google Takeout JSON / CSV | 🔬 Real-export tested (JSON) | Daily steps, sleep, resting heart rate, heart rate and workouts checked against real Fitbit Versa 2 exports from 16 people ([PMData](https://doi.org/10.1145/3339825.3394926)), which found and fixed repeated sleep logs being counted twice; the newer Takeout CSV summaries are synthetic-tested only |
| **Oura** | API v2 JSON, or live sync (`quantified-self-sync`) | 🧪 Synthetic/fixture-tested | Adapter and sync connector tested against generated fixtures and a mocked API, not the live Oura API |
| **Health Connect** | JSON | 🧪 Synthetic/fixture-tested | Tested against generated fixtures |
| **Google Fit** | Takeout JSON / CSV | 🧪 Synthetic/fixture-tested | Tested against generated fixtures |
| **WHOOP** | Developer API v2 JSON | 🧪 Synthetic/fixture-tested, explicitly unverified | Written from WHOOP's published API docs; **not tried against a real account** ([docs/importing.md](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/importing.md)) |
| **OpenHoop** | Day export JSON (`openhoop_days.json`) | 🧪 Synthetic/fixture-tested | Tested against `sample_data/openhoop_sample.json`, which OpenHoop's own CLI made from its simulated band; not compared with a real band's export yet |
| **CSV** | Generic tabular | ➖ N/A (no vendor format to validate) | Correctness depends on your own column mapping, not adapter parsing |

### Metrics Supported Out of the Box

| Metric | Category | Standard Unit | Notes |
| :--- | :--- | :--- | :--- |
| 👟 **Steps** | Activity | count | Daily total from one source per day, so two devices are never added together |
| 😴 **Sleep** | Recovery | hours | Time asleep per night, from one source per day |
| ❤️ **Resting Heart Rate** | Cardiovascular | bpm | Daily baseline tracking & anomaly detection |
| 💓 **Heart Rate** | Cardiovascular | bpm | Daily mean, from one source per day |
| 📈 **HRV** (Heart Rate Variability) | Recovery | ms | HRV is stored in milliseconds with measurement-algorithm provenance. SDNN and RMSSD are distinct statistics and are not interchangeable. Analytics prevent incompatible algorithms from being silently combined. |
| ⚖️ **Weight** | Measurements | kg | Latest reading of the day (lb converted) |
| 🏋️ **Workouts** | Activity | minutes | Daily workout minutes, plus individual workout sessions (activity, duration, intensity, heart rate) |
| 🙂 **Mood** | Wellness | 1-10 scale | Subjective well-being logs |
| 💧 **Water Intake** | Nutrition | ml | Daily fluid tracking |

*The schema is fully extensible with custom metric definitions in `metric_registry.py`.*

---

## 🔌 Client Compatibility

| Client / Assistant | Compatibility | Documentation |
| :--- | :---: | :--- |
| **Claude Desktop** | ✅ Official Support | [Claude Desktop Setup Guide](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/clients/claude-desktop.md) |
| **Cursor** | ✅ Full Support | [Cursor IDE Setup Guide](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/clients/cursor.md) |
| **Windsurf** | ✅ Full Support | Configure via `mcp_config.json` |
| **LM Studio** | ✅ Local AI | [LM Studio Setup Guide](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/clients/lm-studio.md) |
| **Open WebUI** | ✅ Self-Hosted | [Open WebUI Setup Guide](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/clients/open-webui.md) |
| **Android Health Connect** | ✅ Export & Ingest | [Health Connect Guide](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/clients/android-health-connect.md) |

---

## 🛠️ Operations & Data Safety

### Atomic WAL Backups
Never copy `health.db` while your server or MCP client is running: SQLite runs in WAL mode, meaning uncommitted writes live in `health.db-wal`. 

Use the built-in backup CLI, which takes a live, consistent snapshot:

```bash
# Create a verified snapshot:
quantified-self-backup create ~/backups/health-2026-11-04.db

# Safe restore (checks schema integrity before moving old DB aside):
quantified-self-backup restore ~/backups/health-2026-11-04.db
```

### Diagnostics
Run anytime to check your Python runtime, database version, and environment configuration:

```bash
quantified-self-doctor
```

### Live Auto-Sync
`quantified-self-sync` keeps `health.db` current without manual exports. Everything it fetches goes through the same adapters and import pipeline as `quantified-self-init-db`, so deduplication, provenance and evidence checks behave exactly as for a file import. Credentials live in your OS keychain, never in the database.

```bash
pip install 'quantified-self-mcp[sync]'       # OS keychain support (keyring)

# Oura (API v2). Oura requires OAuth2: register an app at https://cloud.ouraring.com/oauth/applications
# with the redirect URI http://127.0.0.1:8789/callback, then:
quantified-self-sync connect oura             # opens the consent page; tokens go to the keychain
quantified-self-sync sync                     # incremental; the first run pulls the last 30 days (--days N)

# Apple Health, pushed from the phone by Health Auto Export or an iOS Shortcut
quantified-self-sync connect listen           # creates and prints the bearer token once (interactive terminal only)
quantified-self-sync connect listen --rotate  # replaces a lost token (stored tokens are never printed again)
quantified-self-sync listen                   # POST /ingest/apple-health on 127.0.0.1:8787

# Run sync every 6 hours with launchd (macOS) or systemd --user (Linux); no Docker
quantified-self-sync schedule install --every 6h
quantified-self-sync status                   # cursor, last success and last error per stream
```

Oura's `daily_activity`, `sleep` and `workout` collections are synced (steps, sleep duration, RMSSD HRV, lowest night heart rate, workout minutes). On a headless machine, put credentials in environment variables instead of the keychain: `QS_OURA_TOKEN` (a bearer token, used as is and never refreshed) and `QS_LISTEN_TOKEN`. See [Automated Apple Health Sync](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/apple-health-auto-sync.md) to set up the phone, and [Adding a Connector](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/adding-a-connector.md) to contribute one.

### Optional HTTP Transport
stdio is the default and needs no configuration. HTTP starts only with `--transport http` (setting `PORT` or `FASTMCP_HOST` does not start it) and requires a bearer token in `HEALTH_HTTP_BEARER_TOKEN`:

```bash
# A random token for this shell. It is not saved anywhere by the server.
export HEALTH_HTTP_BEARER_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
quantified-self-mcp --transport http --port 8000   # http://127.0.0.1:8000/mcp
```

Every HTTP request must send `Authorization: Bearer <token>`, or gets 401. Tokens in the URL are not accepted. The token must be at least 32 characters (letters, digits and `-._~+/`, optionally ending in `=`); without a valid one the server does not start. This also applies to `uvicorn server:app` and `fastmcp run`.

- **Client setup:** configure your MCP client to send that header. For local development, export the variable in the shell that starts both the server and the client.
- **Rotation:** set a new value, restart the server, then update clients. There is one token, so the old one stops working at restart.
- **Network use:** the server speaks plain HTTP. Beyond loopback, put a TLS-terminating reverse proxy in front, have it pass `Authorization` through unchanged, and block direct access to the server's port. Keep the token in your platform's secret store.

To block DNS rebinding, requests get HTTP 403 unless their `Host` is `localhost`, `127.0.0.1` or `::1`, and any request that carries an `Origin` header is refused unless that origin is listed exactly. Non-browser MCP clients send no `Origin` and need no configuration.

```bash
# Browser-based client (e.g. the MCP Inspector's direct mode): trust its exact origin
export HEALTH_HTTP_ALLOWED_ORIGINS=http://localhost:6274
# Non-loopback bind (container, LAN, reverse proxy): list the hostname clients use
export FASTMCP_HOST=0.0.0.0 HEALTH_HTTP_ALLOWED_HOSTS=mcp.example.internal
```
Both are comma-separated, exact-match lists: hosts are hostnames or IP addresses without a port, and origins are `scheme://host[:port]`. Wildcards are refused, and an invalid entry stops the HTTP server from starting. On Fly.io (and so on Manufact), the app's own `<FLY_APP_NAME>.fly.dev` hostname is trusted automatically; a custom domain still needs `HEALTH_HTTP_ALLOWED_HOSTS`. These checks run before, and in addition to, the token check. See [SECURITY.md](https://github.com/Thecimal/quantified-self-mcp/blob/main/SECURITY.md).

---

## 📚 Documentation

Deep-dive documentation and technical specs:

* **[Getting Started (15-minute walkthrough)](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/getting-started.md)**
* **[Complete Tool Catalog (20 Tools)](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/tools.md)**
* **[Data Import Guide (Apple Health, Health Auto Export, Garmin, Fitbit, Oura, Health Connect, Google Fit, WHOOP, CSV)](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/importing.md)** · [HRV measurement algorithms](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/importing.md#hrv-measurement-algorithm)
* **[Fixtures & Real-Data Tests](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/fixtures.md)** · [Adapter Validation Guide](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/adapter-validation.md) · [Known Limitations](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/limitations.md)
* **[Automated Apple Health Sync (webhook receiver, iOS Shortcuts & `launchd`/`cron`)](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/apple-health-auto-sync.md)** · [Adding a Sync Connector](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/adding-a-connector.md)
* **[Client Setup Guides](https://github.com/Thecimal/quantified-self-mcp/tree/main/docs/clients)**
* **[Security Policy](https://github.com/Thecimal/quantified-self-mcp/blob/main/SECURITY.md)** · [Threat Model](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/security/THREAT_MODEL.md) · [Data Flow](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/security/DATA_FLOW.md) · [Readiness Assessment (internal, not a certification)](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/security/SECURITY_READINESS.md)
* **[Contribution Guidelines](https://github.com/Thecimal/quantified-self-mcp/blob/main/CONTRIBUTING.md)**
* **[Changelog](https://github.com/Thecimal/quantified-self-mcp/blob/main/CHANGELOG.md)**

---

## 🤝 Contributing

Contributions are warmly welcomed! We are actively looking for contributions in:
- New wearable & CGM adapters (Dexcom Clarity CSV, binary Garmin `.fit`)
- Real-export validation for every adapter except Fitbit (WHOOP v2 has never seen a real account): run an import with `--report` and file an [Import check](https://github.com/Thecimal/quantified-self-mcp/issues/new?template=import_report.yml). It asks for counts only, never your health values. Found a day that differs from your app? [Import problem](https://github.com/Thecimal/quantified-self-mcp/issues/new?template=adapter-report.yml) takes a sample sanitized with `scripts/sanitize_export.py` ([guide](https://github.com/Thecimal/quantified-self-mcp/blob/main/docs/adapter-validation.md)). Garmin owners: comparing one night's imported HRV with Garmin Connect would show whether its HRV fields are RMSSD.
- Practical effect-size / minimum-detectable-change evaluators
- Shareable automated local sync recipes (iOS `.shortcut` templates, companion collectors)

Please review [`CONTRIBUTING.md`](https://github.com/Thecimal/quantified-self-mcp/blob/main/CONTRIBUTING.md) and [`CODE_OF_CONDUCT.md`](https://github.com/Thecimal/quantified-self-mcp/blob/main/CODE_OF_CONDUCT.md) before opening a pull request.

If Quantified Self MCP is useful to you, a ⭐ on [GitHub](https://github.com/Thecimal/quantified-self-mcp) helps other people find it, and an [Import check](https://github.com/Thecimal/quantified-self-mcp/issues/new?template=import_report.yml) from your own export helps make it work for them.

---

## 📄 License

Licensed under the [MIT License](https://github.com/Thecimal/quantified-self-mcp/blob/main/LICENSE).
