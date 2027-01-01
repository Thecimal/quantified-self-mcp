# Importing Health Data

Just trying it out? Start with the demo data in [getting-started.md](getting-started.md), and keep your own data in a
separate database file from the demo.

Quantified Self MCP stores your health history in a local SQLite database (`data/health.db` in a source
checkout, the per-user data directory when installed; `--db-path` or `HEALTH_DB_PATH` overrides).
You can import data from CSV exports, Apple Health (`.zip` or `export.xml`), Health Auto Export JSON, HealthSave CSV/JSON, Garmin Connect GDPR JSON/CSV, Fitbit Google Takeout JSON/CSV, Oura Ring API (v2) JSON, Android Health Connect JSON, Google Fit Takeout, WHOOP Developer API (v2) JSON, or an OpenHoop day export using `quantified-self-init-db` (or `python init_db.py`).

## Quick Start

```bash
# Instant demo mode (seeds 60 days of realistic sample data):
quantified-self-init-db --demo

# From CSV
quantified-self-init-db export.csv

# From Apple Health (.zip directly, or extracted export.xml)
quantified-self-init-db export.zip

# From Health Auto Export (iOS JSON)
quantified-self-init-db hae.json --source health-auto-export

# From HealthSave (iOS CSV or JSON)
quantified-self-init-db healthsave_export.csv --source healthsave

# From Garmin Connect GDPR export (.zip, directory, JSON, or Activities.csv)
quantified-self-init-db garmin_export.zip --source garmin

# From Fitbit Google Takeout (.zip, directory, JSON, or CSV)
quantified-self-init-db takeout-fitbit.zip --source fitbit

# From Android Health Connect JSON (or .zip containing JSON)
quantified-self-init-db health-connect.json --source health-connect

# From Google Fit (Google Takeout .zip, directory, CSV, or JSON)
quantified-self-init-db takeout-google-fit.zip --source google-fit

# From WHOOP Developer API JSON
quantified-self-init-db whoop.json --source whoop

# From Oura Ring API (v2) JSON
quantified-self-init-db oura.json --source oura

# From an OpenHoop day export (WHOOP 5.0 / MG without a membership)
quantified-self-init-db openhoop_days.json --source openhoop
```

## HRV measurement algorithm

`hrv_ms` is stored in milliseconds, but SDNN and RMSSD are different statistics and are not interchangeable: there is
no reliable conversion between them. Every HRV observation therefore records the algorithm its *provider field*
states, as `hrv_algorithm` (`sdnn`, `rmssd` or `unknown`), and the field it was read from, as `source_field`. The
algorithm is never inferred from a device, app or importer name.

| Importer | Field | `hrv_algorithm` |
| :--- | :--- | :--- |
| Apple Health | `HKQuantityTypeIdentifierHeartRateVariabilitySDNN` | `sdnn` |
| Health Auto Export, HealthSave | `heart_rate_variability` (HealthKit's only HRV type, SDNN) | `sdnn` |
| WHOOP | recovery `score.hrv_rmssd_milli` | `rmssd` |
| Oura | sleep `average_hrv` (documented by Oura as RMSSD) | `rmssd` |
| OpenHoop | `hrv` (defined in the export as RMSSD during sleep) | `rmssd` |
| Health Connect | `HeartRateVariabilityRmssdRecord`, or a `heartRateVariabilityRmssd` field | `rmssd` |
| Health Connect | `HeartRateVariabilityRecord.heartRateVariabilityMillis` | `unknown` |
| Fitbit | CSV `rmssd` column, JSON `value.rmssd` | `rmssd` |
| Fitbit | a bare number in a file whose name mentions HRV | `unknown` |
| Garmin | `rmssd` | `rmssd` |
| Garmin | `hrvValue`, `lastNightAvg` | `unknown` |
| CSV, `log_daily_metric`, `log_measurement` | — | `unknown` |

The analytics tools never combine values that are not one statistic. A baseline, trend, anomaly scan, period
comparison, correlation or explanation whose window holds SDNN and RMSSD, or an `unknown` value alongside any other
(including `unknown` values from a different source or field), is refused with the error code
`incompatible_statistics`, naming each algorithm and where it came from; nothing is computed. A narrower window
holding one algorithm works as usual. `get_recent_changes` and `explain_metric_change` leave such a metric out and
list it in `incompatible_metrics`, `read_health_data` returns the rows but no HRV summary, and
`get_metric_history` labels each point's algorithm. The daily value of a day never averages two algorithms.

**Garmin:** the export's `hrvValue` and `lastNightAvg` fields do not state which statistic they are, so they are
stored as `unknown` rather than assumed to be RMSSD. Only a field named `rmssd` is recorded as RMSSD.

**Databases created before this:** existing HRV values never recorded where they came from, so they are marked
`unknown`. Re-run the import for each source with this release to record the algorithm its fields state; the
unknown rows are replaced, not duplicated.

## Device model provenance

Each measurement has three separate fields that answer different questions:

| Field | Meaning |
| :--- | :--- |
| `source` | The device or app *name* the provider gives (it can be user-chosen), or the importer's name when none is given |
| `importer` | The import path that read the file |
| `device_model` | The device model the export itself states, or `NULL` (unknown) |

`device_model` is never derived from `source`, `importer` or any other name. It is read from:

| Importer | Field | Notes |
| :--- | :--- | :--- |
| Apple Health | `device` attribute: `hardware` (e.g. `Watch6,2`), else a specific `model` | A bare family such as `Watch` or `iPhone` stays unknown |
| Health Connect | `metadata.device.model` | Stored only for steps, sleep, workout minutes and HRV, and only when every record behind a day total states the same model |
| Garmin | activity `deviceName` | Activity `heart_rate` and `workout_minutes` only; checked against fixtures, not a real export |

All other importers, CSV and manual logs leave it unknown. Rows stored before this field existed stay `NULL`;
re-running an import of an export that states a model fills it in (reported as updated rows).

Different devices may not be interchangeable: sensors, sampling and vendor processing differ, so a change of device
can look like a change in you. When known models differ inside a window or between compared windows,
`data_health` reports `MIXED_SOURCES` with `device_model_changed_within_window` or
`device_model_changed_between_windows`, and the claim is capped. Values are never corrected or calibrated across
devices. A missing model is not evidence of the same device or a different one.

### Device-specific baselines

By default `get_baseline` uses every day in the window, whichever device produced it. With `device_model` set to an
exact stored value (for example `Watch6,2`), it uses only the days whose daily value rests entirely on that model.
The value is the same one the normal projection produced, so source priority, deduplication and aggregation are
unchanged. Trends, comparisons, anomalies and correlations have no device filter.

A day is excluded whole when any observation behind its value has an unknown model or another model, or when source
priority picked a source that is not this model. Nothing is re-averaged, so a device's data can go unused on days it
overlaps another. `device_filter` reports the eligible days and observations and what was excluded.

A filtered claim is never ranked above the unfiltered claim for the same window
(`device_filter_does_not_raise_evidence_tier`). Selecting one model says nothing about whether its sensor is
accurate, and two units of the same model cannot be told apart. For `hrv_ms`, the algorithm check still covers every
observation in the window, so a mix of algorithms is refused even if the selected model uses only one.
Validation of a device across a population does not establish how accurate it is for one person, and nothing here
claims any device is accurate. See [Issue #99](https://github.com/Thecimal/quantified-self-mcp/issues/99).

## Supported Import Formats

### 1. CSV (`--source csv`)

By default, `.csv` files are expected to have a `date` column (format `YYYY-MM-DD`) and one or more metric columns:

* `steps` (count)
* `sleep_hours` (hours)
* `resting_heart_rate` (bpm)
* `heart_rate` (bpm)
* `hrv_ms` (ms) — stored with `hrv_algorithm` `unknown`: a CSV column does not say which statistic it holds (see [HRV measurement algorithm](#hrv-measurement-algorithm))
* `weight_kg` (kg)
* `workout_minutes` (minutes)
* `mood` (scale 1–10)
* `water_ml` (mL)

#### Column Mapping (`--map`)

If your CSV uses different column headers, map them without modifying the source file:

```bash
quantified-self-init-db my_fitbit_data.csv \
  --map date="Date" \
  --map steps="Daily Steps" \
  --map sleep_hours="Hours Slept" \
  --map resting_heart_rate="Resting HR"
```

### 2. Apple Health (`--source apple-health`)

Export your health data directly from your iPhone:
1. Open the **Health** app on iOS.
2. Tap your profile icon in the top right.
3. Tap **Export All Health Data**.
4. Import the downloaded `export.zip` directly (or extract `export.xml` first) — both stream-parse `export.xml` via `iterparse` without loading the whole tree into memory:
   ```bash
   quantified-self-init-db export.zip --report
   ```

> [!TIP]
> To avoid manual weekly exports, see [Automated Apple Health Sync](apple-health-auto-sync.md) for iOS Shortcuts + incremental CSV sync recipes.

### 3. Android Health Connect (`--source health-connect`)

Health Connect records exported to JSON via apps like *Health Data Export* can be imported directly:

```bash
quantified-self-init-db health-connect.json --source health-connect --report
```

See [Android Health Connect Setup Guide](clients/android-health-connect.md) for step-by-step instructions.

### 4. WHOOP Developer API JSON (`--source whoop`)

JSON saved from the [WHOOP Developer API](https://developer.whoop.com/api) (v2): a JSON array of records, or one
`{"records": [...]}` collection response. Records from `/v2/recovery`, `/v2/activity/sleep` and
`/v2/activity/workout` can be concatenated into one array; each record is recognised by its own shape.
`--source whoop` is required (a `.json` file is never auto-detected).

```bash
quantified-self-init-db whoop.json --source whoop --report
```

This is **not** the CSV export in the WHOOP app, whose column headers are not documented and are not parsed.
The adapter was written against the sample responses in WHOOP's v2 API documentation and tested only on
synthetic data built from them (`sample_data/whoop_sample.json`); it has not been tried against a real
account, and other API versions are not covered.

| Metric | Read from | Rule |
| --- | --- | --- |
| `sleep_hours` | sleep `score.stage_summary` | light + slow-wave + REM time, in hours (awake and in-bed time not counted); naps are included; needs `score_state` `SCORED`; counted toward the local day you woke up |
| `resting_heart_rate` | recovery `score.resting_heart_rate` | needs `SCORED`; dated by the sleep it points to, which must be in the same file |
| `hrv_ms` | recovery `score.hrv_rmssd_milli` | an **RMSSD** (`hrv_algorithm` `rmssd`), not Apple Health's SDNN; the analytics never combine the two |
| `workout_minutes` | workout `end` minus `start` | counted toward the local start day; needs no score |

Each value is kept as its own observation with the source `WHOOP`, so it can be told apart from other devices.
Local time is the record's UTC time plus its `timezone_offset`. A record repeated in the file is imported once,
and the result does not depend on record order. A record that cannot be read (bad timestamp, missing field, value
out of range, recovery whose sleep is absent) is skipped and counted, and the rest still import. Records that are
not `SCORED` and anything else in the file (cycles, strain, SpO2, skin temperature, respiratory rate, heart-rate
zones, sport type, energy) are listed under "Unsupported" by `--report` and are not stored.

### 5. Oura Ring API (v2) JSON (`--source oura`)

JSON exported from the Oura Ring API (v2) or user archive exports (arrays, `{"data": [...]}`, or multi-endpoint collections):

```bash
quantified-self-init-db oura.json --source oura --report
```

`--source oura` is required (`.json` files are not auto-detected).

| Metric | Read from | Rule |
| --- | --- | --- |
| `sleep_hours` | `total_sleep_duration` | Duration in seconds converted to hours |
| `steps` | `steps` (daily activity) | Total daily steps |
| `resting_heart_rate` | `lowest_heart_rate` | Lowest resting heart rate observed during sleep |
| `hrv_ms` | `average_hrv` | Average RMSSD (ms), `hrv_algorithm` `rmssd` |
| `workout_minutes` | `duration` (workout sessions) | Workout duration in minutes |

Each value is stored as an observation tagged with `source="Oura"` and provenance metadata.

### 6. Google Fit / Google Takeout (`--source google-fit`)

Export your Google Fit history from [Google Takeout](https://takeout.google.com/) (select **Fit**) and pass the downloaded `.zip`, the extracted `Takeout/Fit/` directory, `Daily activity metrics.csv`, `All Data/*.json`, or `All Sessions/*.json`:

```bash
quantified-self-init-db takeout-google-fit.zip --source google-fit --report
```

| Metric | Read from | Rule |
| --- | --- | --- |
| `steps` | `com.google.step_count.delta` / `Step count` | Summed per day |
| `heart_rate` | `com.google.heart_rate.bpm` | Averaged per day |
| `weight_kg` | `com.google.weight` / `Average weight (kg)` | Latest reading per day |
| `sleep_hours` | `com.google.sleep.segment` / sleep sessions | Asleep stages (`2, 4, 5, 6`) summed per day |
| `workout_minutes` | `All Sessions` / `com.google.active_minutes` / `Move Minutes count` | Active workouts summed per day |
| `water_ml` | `com.google.hydration` | Liters converted to mL |

When both granular `All Data` / `All Sessions` JSONs and `Daily activity metrics.csv` are present in the same Takeout archive, `Daily activity metrics.csv` only fills in days/metrics not already covered by `All Data` / `All Sessions` so nothing is double-counted.

### 7. Fitbit Google Takeout (`--source fitbit`)

Export your Fitbit archive from [Google Takeout](https://takeout.google.com/) and pass the `.zip` archive, extracted folder, or individual JSON/CSV files:

```bash
quantified-self-init-db takeout-fitbit.zip --source fitbit --report
```

| Metric | Read from | Rule |
| --- | --- | --- |
| `steps` | `steps-*.json` | Summed per day |
| `sleep_hours` | `sleep-*.json` (`minutesAsleep`) | Converted to hours (`dateOfSleep` day) |
| `resting_heart_rate` | `resting_heart_rate-*.json` / `daily_resting_heart_rate.csv` | Daily mean (zero sentinels ignored) |
| `heart_rate` | `heart_rate-*.json` (`value.bpm`) | Daily mean |
| `hrv_ms` | HRV CSV summaries (`rmssd`) / JSON `rmssd` | RMSSD (ms), `hrv_algorithm` `rmssd`; a bare value in an HRV-named file is `unknown` |
| `weight_kg` | `weight-*.json` (`kg` or `lb`) | Latest reading per day (`lb` converted to `kg`) |
| `workout_minutes` | `exercise-*.json` (`activeDuration` / `duration`) | Milliseconds converted to minutes |

Each observation is validated through the canonical contract and tagged with `source="Fitbit"`.

### 8. Garmin Connect GDPR Export (`--source garmin`)

Request your Garmin Connect bulk data export from Garmin Account Management (or export `Activities.csv` from Garmin Connect web) and pass the `.zip`, extracted `DI_CONNECT/` directory, JSON, or CSV file:

```bash
quantified-self-init-db garmin_export.zip --source garmin --report
```

| Metric | Read from | Rule |
| --- | --- | --- |
| `steps` | `UDSFile_*.json` (`totalSteps`) | Daily count |
| `resting_heart_rate` | `UDSFile_*.json` (`restingHeartRate`) | Daily resting heart rate (bpm) |
| `sleep_hours` | `*_sleepData.json` (deep + light + REM stages) | Summed asleep seconds converted to hours (`OFF_WRIST` ignored) |
| `workout_minutes` | `*summarizedActivities.json` / `Activities.csv` | `duration` (ms) or `durationInSeconds` / `Time` converted to minutes |
| `heart_rate` | `*summarizedActivities.json` (`avgHr`) / `Activities.csv` (`Avg HR`) | Daily mean |
| `weight_kg` | Biometric `weight` records (grams -> kg) | Latest reading per day |
| `hrv_ms` | Wellness HRV (`hrvValue` / `rmssd` / `lastNightAvg`) | HRV (ms): `rmssd` only from the `rmssd` field; `hrvValue` and `lastNightAvg` state no statistic and are `unknown` |

Observations carry `source="Garmin"` (or `deviceName` when present in activity summaries). Binary `.fit` files are not currently parsed.

### 9. Health Auto Export JSON (`--source health-auto-export`)

Import JSON payloads generated by the iOS **Health Auto Export** app (`{"data": {"metrics": [...], "workouts": [...]}}`):

```bash
quantified-self-init-db hae.json --source health-auto-export --report
```

Supports `step_count`, `sleep_analysis`, `resting_heart_rate`, `heart_rate`, `heart_rate_variability`, `weight_body_mass` / `body_mass` (`lb` -> `kg`), `apple_exercise_time`, `dietary_water` (`L` / `fl_oz_us` -> `mL`), and `workouts` (avoiding double-counting `apple_exercise_time` on days with workouts).

### 10. HealthSave CSV or JSON (`--source healthsave`)

Import a file exported by the iOS **HealthSave** app (`healthsave_export_<timestamp>.csv` or `.json`). Both hold one row per value (`Date,Metric,Value,Unit,Source`, or a JSON array of `{"date", "metric", "value", "unit", "source"}` objects):

```bash
quantified-self-init-db healthsave_export.csv --source healthsave --report
```

Supports `step_count`, `sleep_total` (one merged row per night), `resting_heart_rate`, `heart_rate`, `heart_rate_variability` (SDNN), `body_mass` (`lb` -> `kg`), `workout_duration`, `apple_exercise_time` and `dietary_water`. Day totals (steps, water, exercise time) are exported as a `Total (deduplicated)` row plus one row per source; only the total is kept, so a day is not counted twice. `apple_exercise_time` is used only on days without a workout. Other metrics (sleep stages, workout calories, nutrition and so on) are listed as unmapped in `--report`. HealthSave's free exports cover up to 7 days at a time; longer ranges need its one-time Pro purchase.

### 11. OpenHoop day export (`--source openhoop`)

Import `openhoop_days.json` from [OpenHoop](https://github.com/DarioDML/OpenHoop), an open source app that reads WHOOP 5.0 and MG bands without a WHOOP account. Make the file in the app (You → Import, export and donate → Days for your AI assistant) or with its CLI (`npm run openhoop -- export --days --dir <folder>`).

```bash
quantified-self-init-db openhoop_days.json --source openhoop --report
```

| OpenHoop metric | Stored as | Notes |
| :--- | :--- | :--- |
| `steps` | `steps` | The band's count for that day |
| `time_asleep` | `sleep_hours` | Minutes to hours; the main night only, naps are not in the export |
| `resting_heart_rate` | `resting_heart_rate` | OpenHoop's definition: lowest 5-minute average during sleep |
| `hrv` | `hrv_ms` | RMSSD during sleep |

Readiness, sleep score, load, time in bed, sleep need, sleep debt, respiratory rate, blood oxygen and skin temperature have no canonical metric yet. They are not stored; `--report` lists each with the number of days that had a value.

- A `null` is left out, never stored as zero. The export gives the reason per metric (for example `no-sleep`); that reason is not stored.
- The file declares the unit of every metric. If one of the four above is not in the expected unit, the import stops instead of guessing.
- Days are already your local days, without a time of day, so values are stored at noon.
- Days flagged `partial-day` are imported as they are, and the last day may still be running. Import a later export to update them.

---

## Import Options & CLI Flags

| Flag | Description |
| --- | --- |
| `--demo` | Seed the database with 60 days of synthetic health data for instant testing without an external file. |
| `--source {auto,csv,apple-health,health-connect,google-fit,whoop,oura,fitbit,garmin,health-auto-export,healthsave,openhoop}` | Explicitly declare format. Defaults to auto-detection (`.xml` or an Apple Health `export.zip` -> `apple-health`, otherwise `csv`; JSON formats always require `--source`). |
| `--replace` | Wipe existing tables before importing instead of incrementally appending/upserting. |
| `--report` | Print detailed import metrics: date range, records imported, skipped records, and unmapped types. |
| `--map COLUMN=HEADER` | Rename CSV columns to standard schema names (repeatable). |
| `--db-path DB_PATH` | Path to destination SQLite database (defaults to `$HEALTH_DB_PATH` or `data/health.db`). |

## Incremental Imports

Running `quantified-self-init-db` without `--replace` performs an incremental upsert:
* New dates and raw observations are merged with existing records.
* Each import run is recorded in the `imports` table with timestamps, row counts, and error tracking.
* Check past imports at any time via the MCP `get_import_status` tool or CLI.
