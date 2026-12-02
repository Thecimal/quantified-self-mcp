# Automated Apple Health Sync

Apple sandboxes HealthKit to iOS and watchOS with no public cloud REST API, which means desktop tools cannot pull HealthKit directly without an iOS intermediary.

However, **`quantified-self-init-db` supports incremental upserts by default**: running it on a daily CSV merges new rows into `health.db` without wiping your existing history (historical records are only cleared if you pass `--replace`). Once your initial `export.zip` history is imported, you never need to re-export your entire Apple Health archive manually.

---

## Option 1: iOS Shortcuts + iCloud Drive (Free & Built-In)

You can use Apple's built-in **Shortcuts** app to append yesterday's metrics to a CSV in iCloud Drive, then automatically ingest that CSV on your Mac or Linux machine.

### 1. Create the iOS Shortcut Automation

1. Open the **Shortcuts** app on your iPhone → **Automation** → **+** → **Time of Day** (e.g., `07:00` daily, **Run Immediately**).
2. Add actions to query HealthKit samples for **Yesterday** using **Find Health Samples**:
   - **Steps** (sum)
   - **Resting Heart Rate** (average)
   - **Heart Rate Variability** (average, in ms)
   - **Sleep Analysis** (duration in hours)
3. Format a single CSV line using the canonical column headers:
   ```csv
   date,steps,sleep_hours,resting_heart_rate,hrv_ms
   2026-12-01,8420,7.4,56,48.5
   ```
4. Save or overwrite a daily file (e.g., `daily_health.csv`) inside an iCloud Drive folder synced to your computer, such as `iCloud Drive/QuantifiedSelf/daily_health.csv`.

> [!TIP]
> **Keep the file tiny:** Overwriting a small rolling file (e.g., the last 7 days) or a per-day file (`2026-12-01.csv`) keeps imports instant. Because `quantified-self-init-db` upserts by date and `source_record_id`, re-importing overlapping days is safe and idempotent.

### 2. Auto-Ingest on Your Mac (`launchd`)

Create `~/Library/LaunchAgents/com.quantifiedself.sync.plist` (replace paths with your username and installed binary):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.quantifiedself.sync</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string>
    <string>-c</string>
    <string>quantified-self-init-db "$HOME/Library/Mobile Documents/com~apple~CloudDocs/QuantifiedSelf/daily_health.csv"</string>
  </array>
  <key>WatchPaths</key>
  <array>
    <string>/Users/YOUR_USER/Library/Mobile Documents/com~apple~CloudDocs/QuantifiedSelf/daily_health.csv</string>
  </array>
</dict>
</plist>
```

Load it once:

```bash
launchctl load ~/Library/LaunchAgents/com.quantifiedself.sync.plist
```

Whenever iCloud syncs an updated `daily_health.csv`, macOS triggers `quantified-self-init-db` automatically.

---

## Option 2: Health Auto Export (iOS App) — JSON or CSV

If you prefer a turnkey iOS app instead of building a Shortcut:

### Direct JSON (`--source health-auto-export`, Recommended)

1. Configure **Health Auto Export** on iOS to export daily **JSON** files automatically to iCloud Drive, Dropbox, or Syncthing.
2. Ingest the synced JSON directly with `--source health-auto-export` (supports `step_count`, `sleep_analysis`, `resting_heart_rate`, `heart_rate`, `heart_rate_variability`, `weight_body_mass`, `apple_exercise_time`, `dietary_water`, and `workouts` with device provenance and UTC offsets):

```bash
quantified-self-init-db ~/Sync/HealthAutoExport.json --source health-auto-export
```

### CSV with `--map`

Alternatively, export **CSV** and map custom headers without modifying the file (see [Importing Health Data](importing.md#column-mapping---map)):

```bash
quantified-self-init-db ~/Sync/HealthAutoExport.csv \
  --map date="Date" \
  --map steps="Step Count (count)" \
  --map sleep_hours="Sleep Analysis [Asleep] (hr)" \
  --map resting_heart_rate="Resting Heart Rate (count/min)" \
  --map hrv_ms="Heart Rate Variability (ms)"
```

Run either command via `launchd` (macOS) or `cron` (Linux) once a day:

```cron
15 7 * * * /path/to/.venv/bin/quantified-self-init-db /path/to/HealthAutoExport.json --source health-auto-export
```

---

## Option 3: Quick Daily Check-ins via Your AI Assistant

For subjective metrics Apple Health doesn't track (like `mood`) or quick single-day updates, just ask your connected MCP assistant:

```text
"Log 7.5 hours of sleep, 54 bpm resting heart rate, and mood 4 for yesterday."
```

The assistant uses the `log_daily_metric` MCP tool to write validated observations straight to your local SQLite database.

---

## Verifying Incremental Syncs

Check recent import runs and per-metric freshness anytime via CLI or MCP:

```bash
quantified-self-init-db daily_health.csv --report
```

Or ask your assistant: *"Check my data health and latest import status"* (calls `get_data_status` / `get_import_status`).
