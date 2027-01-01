# Provider / metric compatibility

This table says, per metric and per importer, exactly what kind of evidence backs the claim. See
[Adapter validation](adapter-validation.md) for how to add real-export evidence of your own, and the
[Importer Support & Validation Status](../README.md#importer-support--validation-status) section of the README
for the same four-tier taxonomy at the provider level.

## Legend

| Symbol | Meaning |
|--------|---------|
| 🔬 | **Real-export tested.** Checked against an actual device/account export, independent of the importer code. Currently only Fitbit, via [PMData](https://doi.org/10.1145/3339825.3394926) — see [Real-data tests](fixtures.md#real-data-tests). |
| 🧪 | **Fixture-tested.** A test in `tests/` feeds the adapter a fixture (a file under `sample_data/`, or one built inline in the test) and asserts the resulting value. |
| 🧩 | **Implemented, not fixture-tested.** The importer code and [docs/importing.md](importing.md) say this metric is read from this source, but no test currently asserts a value for it — a real gap, not a rounding error. |
| ❌ | **Not provided by this source.** The vendor export (or, for CSV, the metric's intended use) has no field for this metric; nothing to implement. |

A 🧪 does **not** mean the value has been checked against a real export — only 🔬 does. Implementation and
validation are tracked separately on purpose: see the README section linked above.

Columns: **AH** = Apple Health, **HC** = Health Connect, **GFit** = Google Fit, **HAE** = Health Auto Export,
**HSave** = HealthSave, **OHoop** = OpenHoop, **CSV** = the generic manual/tabular format (`--source csv`, also
used by `log_daily_metric` / `log_measurement`).

| Metric (unit)             | AH  | HC  | WHOOP | Oura | GFit | Fitbit | Garmin | HAE  | HSave | OHoop | CSV |
|----------------------------|-----|-----|-------|------|------|--------|--------|------|-------|-------|-----|
| Steps (count)              | 🧪  | 🧪  | ❌    | 🧪   | 🧪   | 🔬[^steps]   | 🧪  | 🧪   | 🧪    | 🧪    | 🧪  |
| Sleep (hours)               | 🧪  | 🧪  | 🧪    | 🧪   | 🧪   | 🔬[^sleep]   | 🧪  | 🧪   | 🧪    | 🧪    | 🧪  |
| Resting HR (bpm)            | 🧪  | 🧪  | 🧪    | 🧪   | ❌   | 🔬[^rhr]     | 🧪  | 🧪   | 🧪    | 🧪    | 🧪  |
| Heart rate (bpm)            | 🧪  | 🧪  | ❌    | ❌   | 🧪   | 🔬[^hr]      | 🧪  | 🧪   | 🧪    | ❌    | 🧪  |
| HRV (ms)                    | 🧪  | 🧪  | 🧪    | 🧪   | ❌   | 🧪           | 🧪  | 🧪   | 🧪    | 🧪    | 🧪  |
| Weight (kg)                 | 🧪  | 🧪  | ❌    | ❌   | 🧪   | 🧪           | 🧪  | 🧪   | 🧪    | ❌    | 🧪  |
| Workouts (minutes)          | 🧪  | 🧪  | 🧪    | 🧪   | 🧪   | 🔬[^workout] | 🧪  | 🧪   | 🧪    | ❌    | 🧪  |
| Mood (1-10)                 | ❌  | ❌  | ❌    | ❌   | ❌   | ❌           | ❌  | ❌   | ❌    | ❌    | 🧪  |
| Water (mL)                  | 🧪  | ❌  | ❌    | ❌   | 🧪   | ❌           | ❌  | 🧪   | 🧪    | ❌    | 🧪  |

[^steps]: Exact for every participant-day in PMData except up to 3 where Fitbit's own export repeats a minute with conflicting step counts (summed as given, excluded only from the exact-match assertion). See Evidence below.
[^sleep]: Exact, after the fix (pinned by this test) for repeated sleep logs being counted twice. See Evidence below.
[^rhr]: Exact; Fitbit's `0`-with-no-value sentinel day is excluded, same as the importer does. See Evidence below.
[^hr]: Exact, for the PMData participants whose export includes `heart_rate.json`. See Evidence below.
[^workout]: Exact. See Evidence below.

**Body fat is not a supported metric.** There is no `body_fat` key in `metric_registry.py`, so no importer can
write it regardless of what a provider exports. Apple Health's `BodyFatPercentage` record type is explicitly
exercised as an *unmapped* type in `tests/test_apple_health_canonical.py` (`EVERY_TYPE`, alongside
`MindfulSession`) — included on purpose, to pin that it is read and ignored rather than silently dropped by a
future change.

Garmin binary `.fit` files are not parsed by any adapter (GDPR JSON/CSV and `Activities.csv` only); this applies
to every Garmin row above.

## Evidence

Each 🔬 and 🧩 call above, and the exact-value fixture assertions behind the 🧪 cells, trace to:

- **Fitbit (🔬):** `tests/test_real_data_pmdata.py`, run against [PMData](https://doi.org/10.1145/3339825.3394926)
  (16 participants' real Fitbit Versa 2 exports; skipped unless `QS_PMDATA_DIR` is set — see
  [Real-data tests](fixtures.md#real-data-tests)). Every expected value is recomputed from the raw files inside
  the test, independent of `import_adapters.adapt_fitbit`.
  - steps: `test_daily_steps_are_the_sum_of_the_minute_counts`.
  - sleep: `test_each_sleep_log_counts_once_and_no_night_exceeds_a_day`.
  - resting heart rate: `test_resting_heart_rate_is_fitbits_daily_value`.
  - heart rate: `test_heart_rate_is_the_daily_mean_of_the_samples`.
  - workouts: `test_workout_minutes_are_the_exercise_durations`.
  - **Not covered by PMData:** weight and HRV. Fitbit's weight (`weight_kg`) and HRV (`hrv_ms`) are fixture-tested
    only (`tests/test_fitbit_adapter.py`), same tier as every other provider — do not read the 🔬 row label as
    covering every Fitbit cell.
- **Apple Health, Health Connect (every 🧪 cell in their columns):**
  `tests/test_apple_health_canonical.py::test_daily_aggregates_are_unchanged_for_a_representative_export` and
  `tests/test_health_connect_canonical.py::test_daily_aggregates_are_unchanged_for_a_representative_export` each
  assert every supported metric's exact daily value from one representative synthetic export.
- **WHOOP:** `tests/test_whoop_adapter.py::test_sample_file_imports_to_the_expected_days_and_observations` and
  `tests/test_whoop_canonical.py` (fixture `sample_data/whoop_sample.json`).
- **Oura:** `tests/test_oura_adapter.py::test_oura_adapter_parses_sleep_and_activity` and
  `::test_oura_adapter_end_to_end_import` (fixture built inline in the test; no committed `sample_data` file —
  see [fixtures.md](fixtures.md#per-provider-fixtures)).
- **Google Fit:** `tests/test_google_fit_adapter.py::test_google_fit_all_data_json` (`steps`, `heart_rate`,
  `weight_kg`, `sleep_hours`, `water_ml`), `::test_google_fit_daily_activity_metrics_csv` and
  `::test_google_fit_sessions_json_and_skips_still` (`workout_minutes`); fixtures built inline, no committed file.
- **Garmin:** `tests/test_garmin_adapter.py::test_garmin_gdpr_zip_and_activities_csv` asserts all seven metrics
  from one synthetic GDPR-shaped export; `sample_data/garmin_sample.json` covers the JSON-only path
  (`test_garmin_sample_fixture_parses_cleanly`, `test_garmin_end_to_end_init_db`).
- **Health Auto Export:** `tests/test_health_auto_export_adapter.py::test_health_auto_export_sample_fixture`
  (steps, sleep, resting HR, workouts, HRV), `::test_health_auto_export_conversions_and_workout_dedup`
  (weight, water), and `::test_health_auto_export_heart_rate_is_persisted_with_provenance` (heart rate: value,
  unit, timestamp and source through the adapter, the `measurements` table and the `daily_metrics` projection).
- **HealthSave:** `tests/test_healthsave_adapter.py::test_healthsave_csv_sample_keeps_day_totals_and_prefers_workouts`
  asserts all eight metrics it supports from one fixture (`sample_data/healthsave_sample.csv`).
- **OpenHoop:** `tests/test_openhoop_adapter.py::test_openhoop_sample_maps_four_metrics_and_reports_the_rest` asserts
  the four metrics it supports from `sample_data/openhoop_sample.json`, a file OpenHoop's CLI made from its simulated
  band. The export holds no continuous heart rate, weight, workout minutes, mood or water.
- **CSV:** `tests/test_init_db.py::test_read_csv_recognizes_each_documented_alias` parametrizes over every
  documented column (including `heart_rate`, `hrv_ms`, `water_ml`, `mood`), reads each through `_read_csv`, and
  asserts the value comes through; `sample_data/health_sample.csv` plus `tests/test_init_db.py`'s aggregation
  tests cover the sum/mean/last rollup for the metrics it contains.
- **HRV algorithm per provider (`hrv_algorithm`: `sdnn` / `rmssd` / `unknown`), every 🧪 HRV cell:**
  `tests/test_hrv_algorithm_provenance.py` — one test per provider
  (`test_apple_health_hrv_is_sdnn_from_its_record_type_and_stored_so`,
  `test_whoop_hrv_is_rmssd_from_hrv_rmssd_milli`, `test_oura_hrv_is_rmssd_from_average_hrv`,
  `test_health_connect_rmssd_record_is_rmssd_and_a_generic_record_stays_unknown`,
  `test_garmin_fields_that_do_not_state_a_statistic_stay_unknown` plus
  `test_garmin_rmssd_field_is_rmssd_and_field_precedence_is_unchanged`,
  `test_fitbit_rmssd_fields_are_rmssd_and_a_bare_hrv_value_is_unknown`,
  `test_healthkit_exports_carry_sdnn` for Health Auto Export and HealthSave, which both write HealthKit's
  `heart_rate_variability` field). OpenHoop:
  `tests/test_openhoop_adapter.py::test_openhoop_records_carry_their_provenance`.

## Notes

- **HRV:** providers use different algorithms (commonly SDNN vs RMSSD). Each value records its algorithm, and
  the analytics refuse to combine SDNN, RMSSD and unknown values in one result. See
  [HRV measurement algorithm](importing.md#hrv-measurement-algorithm).
- **Garmin HRV is mostly `unknown`.** `hrvValue` and `lastNightAvg` do not state their statistic; only a field
  literally named `rmssd` is recorded as RMSSD.
- **CSV HRV is always `unknown`.** A bare `hrv_ms` column gives no statistic.
- **Multi-source data:** steps are deduplicated per day and sleep uses provenance-checked intervals. See
  [limitations](limitations.md).
- **Time zones, units and duplicates:** each adapter resolves local days from the record's own offset (never
  assumed from the machine running the import), rejects values in the wrong unit rather than guessing, and
  de-duplicates repeated records (see each adapter's docstring in `import_adapters.py`, and
  `tests/test_health_connect_timezone.py`, `tests/test_health_connect_duplicates.py`,
  `tests/test_log_measurement_timezone.py`).

## Keeping this table honest

A 🧪 means a test in `tests/` feeds the adapter a fixture and asserts the metric's exact value; a 🔬 means a
*separate* test checked that value against a real export, independent of the importer. If you change an
adapter, add or update the test first, then update this table (and the Evidence section above) in the same PR.
`tests/test_compatibility_doc_consistency.py` fails the build if this file still contains `TBD`, if a 🔬 cell
names a provider with no real-data test evidence on disk, or if `fixtures.md`'s per-provider table names a
`sample_data/` file that does not exist.
