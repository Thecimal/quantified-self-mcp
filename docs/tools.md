# MCP Tool Reference

Quantified Self MCP exposes **20 tools** and **2 resources** over stdio.

All tools enforce strict input validation and privacy protections (`HEALTH_PRIVATE_FIELDS`). The analytics tools
return raw coverage details (sample size, gaps, `data_health`) alongside a `claim` block that flags weak or
sparse data so the AI assistant does not overstate noisy patterns.

---

## 1. Daily Health Data

* **`read_health_data(start_date=None, end_date=None)`**
  Read day-level summaries of all nine metrics (steps, sleep, resting heart rate, weight, workout minutes, mood, water
  intake, heart rate, HRV) across a date range (default: the 30 days up to today). A metric listed in
  `HEALTH_PRIVATE_FIELDS` is always `null`.
* **`log_daily_metric(date, steps=None, sleep_hours=None, resting_heart_rate=None, weight_kg=None, workout_minutes=None, mood=None, water_ml=None, heart_rate=None, hrv_ms=None)`**
  Record daily summary metrics for a given day. Upserts measurements and updates the `daily_metrics` projection.
* **`clear_metric(date, field)`**
  Reset a single metric for a given day back to `null`.
* **`export_health_data_csv(start_date=None, end_date=None)`**
  Export daily metrics across a date range to a CSV file on disk (the filename is derived from the range). The tool
  returns the file's path and a row count, not the data.

## 2. Granular Observations & Measurements

* **`log_measurement(timestamp, metric, value, unit=None, source=None, source_type=None)`**
  Record an individual timestamped observation with provenance and unit validation.
* **`read_measurements(metric=None, start_date=None, end_date=None, source=None, limit=200)`**
  Retrieve raw individual measurement rows before daily projection.
* **`aggregate_measurements(date, source_priority=None)`**
  Preview daily aggregation results using custom source-priority conflict resolution.
* **`get_metric_provenance(metric, date)`**
  Inspect readings for a specific date broken down by device/source to identify discrepancies. Conflict is evaluated against daily totals for sum metrics (steps, sleep, water, workout minutes) and against average readings for mean and last metrics.

## 3. Workouts & Activity Sessions

* **`log_workout_session(date, activity_type, duration_minutes, start_time=None, intensity=None, avg_heart_rate=None, max_heart_rate=None, source=None, notes=None)`**
  Record a structured exercise session (activity type, duration, timing, intensity, average and peak heart rate, notes).
* **`read_workout_sessions(start_date=None, end_date=None, activity_type=None, limit=200)`**
  Query individual workout sessions with activity and date filtering.

## 4. Analytics & Longitudinal Intelligence

**HRV algorithms.** `hrv_ms` values carry their measurement algorithm (`sdnn`, `rmssd` or `unknown`). Every tool
below that computes a result refuses, with error code `incompatible_statistics`, a window whose `hrv_ms` values are
not one statistic, and computes nothing; on success the result's `hrv_algorithm` names the one algorithm used.
`get_recent_changes` and `explain_metric_change` leave such a metric out and list it in `incompatible_metrics`;
`get_metric_history` returns the points with `hrv_algorithm_by_date` and `hrv_compatibility`. See
[HRV measurement algorithm](importing.md#hrv-measurement-algorithm).

* **`get_baseline(metric, start_date=None, end_date=None, device_model=None)`**
  With `device_model`, a [device-specific baseline](importing.md#device-specific-baselines); the result adds
  `device_filter`.
  Compute the mean, median, standard deviation and sample size for a metric over a window (default: the 90 days up
  to `end_date`), annotated with claim strength.
* **`get_metric_history(metric, start_date=None, end_date=None)`**
  Retrieve a single metric's time series over a date range.
* **`calculate_metric_trend(metric, start_date=None, end_date=None)`**
  Fit a straight-line trend over a window (default: the 30 days up to `end_date`) and report its direction, slope per
  day and r², annotated with claim strength.
* **`detect_metric_anomalies(metric, start_date=None, end_date=None, threshold=3.5)`**
  Flag days whose modified z-score (median and MAD) exceeds `threshold`, over a window (default: the 90 days up to
  `end_date`).
* **`compare_metric_periods(metric, period_a_start, period_a_end, period_b_start, period_b_end)`**
  Compare metrics between two time spans (e.g., this week vs. last week).
* **`find_metric_correlation(metric_a, metric_b, start_date=None, end_date=None, lag_days=0)`**
  Pearson correlation between two metrics' daily values over matching days (default window: the 90 days up to
  `end_date`; `lag_days=1` pairs `metric_a` today with `metric_b` tomorrow). It is an association only, never
  evidence that one metric affects the other. Read `claim.decision` (the tier and `must_state`) before reporting `r`.
* **`get_recent_changes(days=7)`**
  Scan every non-private metric for what changed lately: the last `days` days against the 4x-as-long period before
  them, with any anomalies and the trend inside the recent window.
* **`explain_metric_change(metric, date)`**
  Assemble the facts around a metric's value on one day: it against its 90-day baseline, whether it is an anomaly,
  the trend leading into it, and strongly correlated metrics. It returns facts for the caller to interpret, not a
  causal explanation.

## 5. System Status & Freshness

* **`get_data_status(stale_after_days=2)`**
  Evaluate database freshness, latest recorded dates, total days logged, and coverage gaps. The status
  describes the database as a whole; `stale_metrics` lists each metric whose own latest day is older than
  its threshold (`stale_after_days`, or 30 days for weight and workouts), even when the status is `CURRENT`.
* **`get_import_status(limit=5)`**
  Review recent data imports: source file, importer type, duration, records added, and status.

---

## Resources

* `health://metrics/schema`: each metric's name, valid range and label, and whether it is configured as private.
* `health://day/{date}`: Full daily metric snapshot for a given `YYYY-MM-DD`.

---

## Device model provenance

Measurement rows (`read_measurements`, `log_measurement`) include `device_model` (`null` when unknown). Analytics
disclose a change between known models with the reason codes `device_model_changed_within_window` and
`device_model_changed_between_windows`; claim details list `device_models` and `unknown_device_days` for windows
with at least one known model. See [Importing](importing.md#device-model-provenance).

## Evidence Thresholds & Claim Tiers

Analytics tools classify each conclusion into one of four tiers (`insufficient`, `suggestive`, `detectable_not_meaningful`, `supported`) using the conservative heuristic rules in [`qs_evidence/registry.yaml`](../qs_evidence/registry.yaml) and the evaluators in [`qs_evidence/`](../qs_evidence/):

| Analysis | Hard minimums (below = `insufficient`) | Quality checks that cap at `suggestive` | Current ceiling |
| :--- | :--- | :--- | :--- |
| `trend` | `>= 14` points, `>= 21` day span | `< 60%` coverage, gap `> 4` days, `< 50%` coverage in a window third, `> 35%` weekday/weekend skew, `runs_z < -1.96`, source switch | `supported` (needs practical significance) |
| `window_comparison` | `>= 7` points per window | `< 60%` coverage per window, gap `> 4` days, `< 50%` coverage in a window third, `> 35%` weekday/weekend skew, `runs_z < -1.96`, source switch | `supported` (needs practical significance) |
| `correlation` | `>= 20` paired days | `< 60%` coverage, gap `> 5` days, `< 50%` coverage in a window third, `> 35%` weekday/weekend skew, `runs_z < -1.96`, source switch | `suggestive` (`practical_not_evaluated`) |
| `anomaly` | `>= 28` baseline days | Gap `> 4` days, `< 50%` coverage in a window third, `> 35%` weekday/weekend skew, source switch | `suggestive` (`practical_not_evaluated`) |
| `baseline` | `>= 28` baseline days | `< 60%` coverage, gap `> 4` days, `< 50%` coverage in a window third, `> 35%` weekday/weekend skew, `runs_z < -1.96`, source switch | `supported` |

These cutoffs are author-chosen rules of thumb (not clinically validated thresholds) meant to keep an LLM from turning sparse personal logs into confident claims. `correlation` and `anomaly` cap at `suggestive` until they have their own practical-significance logic.

### Practical significance (`trend`, `window_comparison`)

A change can be detectable without being large enough to matter. A trend is judged by its least-squares change between the first and last observation, a comparison by the difference between the two period means.

| Metric | Minimum meaningful change |
| :--- | :--- |
| `steps` | 1000 count |
| `sleep_hours` | 0.5 h |
| `resting_heart_rate` | 3 bpm |
| `weight_kg` | 1 kg |
| `workout_minutes` | 10 min |
| `mood` | 1 point |
| `water_ml` | 250 mL |
| `heart_rate`, `hrv_ms` | none: never assessed |

**These are engineering heuristics, not clinically validated thresholds or recommendations.** They are fixed per metric, in that metric's unit, and do not adapt to the person or the length of the window. `heart_rate` (depends on activity) and `hrv_ms` (depends on the algorithm and the individual) have none.

"Detectable" below means the change is at least 2 standard errors, estimated from the data being judged.

| Result | Highest tier | `must_state` |
| :--- | :--- | :--- |
| Reaches the minimum and is detectable | `supported` | (none) |
| Detectable but below the minimum | `detectable_not_meaningful` | `change_below_practical_threshold` |
| Below the minimum and not detectable | `suggestive` | `change_below_practical_threshold`, `change_within_noise` |
| Reaches the minimum but is not detectable | `suggestive` | `change_within_noise` |
| Trend whose robust (Theil-Sen) change does not reach the minimum, so a few points may be driving it | `suggestive` | `trend_driven_by_few_points` |
| No threshold for the metric, or too little data | `suggestive` | `practical_not_assessed` |

The tier is still the weakest of all dimensions: a large change never overrides too little data, poor coverage, gaps or a source change. The standard error treats days as independent, so it understates noise in autocorrelated series such as weight.
