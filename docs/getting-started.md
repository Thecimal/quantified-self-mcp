# Getting started in about 15 minutes

Install, load synthetic demo data, connect Claude Desktop and ask five questions. You need no health export and
no copy of this repository.

The install and setup commands are in the [README Quick start](../README.md#-quick-start). Follow steps 1–4
there, then come back to check your answers. Client details and troubleshooting are in the
[Claude Desktop guide](clients/claude-desktop.md).

## What is in the demo database

60 days ending yesterday, generated with a fixed seed, so the values are the same on every run and only the
dates move. It is **synthetic**: not yours, and not a realistic physiological model. Each day is drawn
independently (weight alone has a slow built-in drift), so apparent patterns between other metrics are noise.

| Metric | Days with a value (of 60) |
| :--- | ---: |
| `steps`, `sleep_hours`, `resting_heart_rate` | 60 |
| `workout_minutes` | 58 |
| `mood` | 57 |
| `weight_kg` | 55 |
| `water_ml` | 52 |
| `heart_rate`, `hrv_ms` | 0 |

There are daily workout minutes but no individual workout sessions. If the demo is a few days old and the
assistant says the data is stale, run the `--demo` command again: it re-dates the same data.

## Five questions

Your assistant chooses the tool, so it may call a different or additional one. Expand the tool call in your
client to check what it actually returned. Each analytical result has a `claim.decision` with a `tier` and
`must_state` caveats; an answer that drops them is overstating the result.

### 1. "How has my sleep duration changed over the last 30 days?"

**Tool:** `calculate_metric_trend` (`sleep_hours`)

**A good response contains:** 30 days of values, a slope very close to zero with r² near 0, and the tier
`suggestive` with `change_below_practical_threshold` and `change_within_noise`. In plain words: no clear change.

**It should not claim:** that your sleep is improving because the direction field says `increasing`, or give
advice based on that slope.

### 2. "What happened to my resting heart rate during the last month?"

**Tool:** `calculate_metric_trend` (`resting_heart_rate`); `get_metric_history` shows the daily values.

**A good response contains:** 30 days of values, a slight `decreasing` direction with r² near 0, and the tier
`suggestive`.

**It should not claim:** that your fitness or recovery changed, or anything about your health.

### 3. "Which health metrics have the strongest and weakest data coverage over the last 60 days?"

**Tool:** `get_baseline`, once per metric, with `start_date` 60 days ago and `end_date` yesterday.
(`get_data_status` describes the database as a whole, not each metric.)

**A good response contains:** the counts in the table above: steps, sleep and resting heart rate are complete,
water intake is the weakest of the recorded metrics, and heart rate and HRV have no data.

**It should not claim:** that a missing day is a zero, that full coverage means accurate measurements, or that
no HRV data says anything about HRV.

### 4. "What patterns exist between my sleep duration and workout minutes?"

**Tool:** `find_metric_correlation` (`sleep_hours`, `workout_minutes`)

**A good response contains:** a weak correlation (r about 0.2) over 58 paired days, the tier `suggestive`, and
its caveats. The default window is 90 days, longer than the demo, so expect gap and coverage caveats.

**It should not claim:** that workouts improve sleep or sleep drives workouts. Here the two are independent
random numbers, so this is a good example of a correlation that means nothing.

### 5. "Which changes in the last 14 days are statistically supported, and which are only suggestive?"

**Tool:** `get_recent_changes` (`days=14`)

**A good response contains:** a short list of changes, each with its own tier, some `suggestive` and some
`insufficient`. The demo is mostly noise, so expect none to be `supported`; correlations and anomalies are
[capped at `suggestive`](tools.md#evidence-thresholds--claim-tiers) in any case. Which metrics appear can shift
with the day you run the demo.

**It should not claim:** that any change is proven or significant, or that a metric missing from the list did
not change.

## Next

Read [Before trusting an answer](../README.md#before-trusting-an-answer), then
[import your own data](importing.md) into a **different** database file from the demo, and point
`HEALTH_DB_PATH` at it (`quantified-self-doctor --print-config --db-path <file>` prints the new entry).
