# Documentation

Comprehensive guides and technical references for Quantified Self MCP.

## Guides

* **[Getting Started](getting-started.md)**: Install, demo data, Claude Desktop and five example questions.
* **[Importing Health Data](importing.md)**: Importing CSVs, Apple Health (`.zip` / `export.xml`), Oura Ring API (v2) JSON, Android Health Connect, Google Fit Takeout, and WHOOP Developer API (v2) JSON.
* **[Automated Apple Health Sync](apple-health-auto-sync.md)**: Keep `health.db` updated automatically via the local webhook receiver (`quantified-self-sync listen`), iOS Shortcuts, Health Auto Export, and incremental upserts.
* **[Adding a Sync Connector](adding-a-connector.md)**: Write a live sync connector (Strava, WHOOP, Withings, Dexcom, Garmin, Polar, Eight Sleep, ...) in one file, with mocked tests.
* **[Tool Reference](tools.md)**: Full catalog of all 20 MCP tools and resources across data access, measurements, workouts, and analytics.

## MCP Client Setup

Step-by-step connection guides for MCP clients:

* **[Claude Desktop](clients/claude-desktop.md)**: Configuration for macOS, Windows, and Linux.
* **[Cursor](clients/cursor.md)**: Configuration via Cursor Settings and `.cursor/mcp.json`.
* **[LM Studio](clients/lm-studio.md)**: Local LLM tool use via `mcp.json`.
* **[Open WebUI](clients/open-webui.md)**: WebUI integration via `mcpo` proxy.
* **[Android Health Connect](clients/android-health-connect.md)**: Setting up Health Connect JSON exports.

## Diagnostics & Operations

Verify your environment and database setup at any time with the diagnostic tool:

```bash
quantified-self-doctor
# or
python doctor.py
```

Take a consistent snapshot backup while the server is active:

```bash
quantified-self-backup create ~/backups/health-backup.db
```
