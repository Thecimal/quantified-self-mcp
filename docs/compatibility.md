# Provider / metric compatibility

Legend: ✅ supported and covered by a fixture test · 🟡 supported with caveats (see notes) · ❌ not provided by the source · ⬜ not implemented · TBD = not yet verified against the adapter code

| Metric (unit)         | Apple Health | WHOOP (v2) | Oura (v2) | Health Connect | CSV |
|-----------------------|--------------|------------|-----------|----------------|-----|
| Steps (count)         | TBD          | TBD        | TBD       | TBD            | TBD |
| Sleep (hours)         | TBD          | TBD        | TBD       | TBD            | TBD |
| Resting HR (bpm)      | TBD          | TBD        | TBD       | TBD            | TBD |
| HRV (ms)              | TBD          | TBD        | TBD       | TBD            | TBD |
| Weight (kg)           | TBD          | TBD        | TBD       | TBD            | TBD |
| Body fat (%)          | TBD          | TBD        | TBD       | TBD            | TBD |
| Workouts (min / kcal) | TBD          | TBD        | TBD       | TBD            | TBD |
| Mood (1-5)            | ❌           | ❌         | ❌        | ❌             | TBD |
| Water (ml)            | TBD          | TBD        | TBD       | TBD            | TBD |

Not supported: Garmin, Fitbit.

## Notes

- **HRV:** providers use different algorithms (commonly SDNN vs RMSSD). Each
  value records its algorithm, and the analytics refuse to combine SDNN, RMSSD
  and unknown values in one result. See
  [HRV measurement algorithm](importing.md#hrv-measurement-algorithm).
- **Multi-source data:** steps are deduplicated per day and sleep uses
  provenance-checked intervals. See [limitations](limitations.md).

## Keeping this table honest

A ✅ means a test in `tests/` ingests a fixture from `sample_data/` and asserts
the metric lands in the database. If you change an adapter, update this table
in the same PR.
