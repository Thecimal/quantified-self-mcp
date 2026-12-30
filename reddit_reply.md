Right now it expects the unzipped `export.xml` (e.g. `quantified-self-init-db export.xml`) rather than reading the `.zip` archive directly. Under the hood, it stream-parses the XML via `iterparse` so even multi-gigabyte exports won't blow up RAM. (Direct `.zip` extraction support is on the roadmap to make this even smoother).

Regarding keeping it current without doing the manual "Export All Health Data" dance every week:

Apple keeps HealthKit tightly sandboxed to iOS/watchOS (there's no native REST API or open macOS CLI to query HealthKit directly), but **the MCP server natively supports incremental imports** (`quantified-self-init-db` upserts/merges new data without wiping historical records unless you pass `--replace`).

Here are the best ways people keep it updated automatically:

1. **iOS Shortcuts (Native & Free):**
   - Create a personal automation in the iOS Shortcuts app that triggers daily (e.g., every morning or at midnight).
   - Use the "Find Health Samples" action to grab the previous day's metrics (steps, sleep, HRV, RHR) and append/save a CSV file to an iCloud Drive folder (or Syncthing / Dropbox).
   - Set up a simple cron job or `launchd` task on your Mac/PC to run `quantified-self-init-db /path/to/daily.csv` whenever new files land.

2. **Health Auto Export (iOS App):**
   - If you prefer a turnkey tool, apps like *Health Auto Export* can automatically push daily/hourly Apple Health metrics to iCloud Drive, Dropbox, or a local REST/webhook endpoint as CSV or JSON.

3. **Direct via Claude:**
   - For quick day-to-day updates or metrics Apple Health doesn't track (like mood), you can also just tell Claude *"Log 7.5 hours of sleep and 52ms HRV for yesterday"* and it will write directly to the local SQLite DB using the `log_daily_metric` tool.

Hope that helps! If you check out the project and find it useful, I’d really appreciate a star on GitHub — it helps a lot with visibility: [github.com/Thecimal/quantified-self-mcp](https://github.com/Thecimal/quantified-self-mcp) ⭐
