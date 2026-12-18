# Adapter validation

We validate importers against real exports and fix **only demonstrated
compatibility problems**. A fix needs a reproducing sample and a failing test.

## Validating your own export

For each provider you use (Apple Health, Health Auto Export, HealthSave, Garmin, Fitbit, Google Fit, WHOOP,
Oura, Health Connect, CSV):

1. Import into a scratch database with `--report`, then run `quantified-self-doctor`:

   ```bash
   quantified-self-init-db <export> --source <importer> --report --db-path /tmp/qs-test.db
   HEALTH_DB_PATH=/tmp/qs-test.db quantified-self-doctor
   ```

   The `--report` summary has counts only. Sharing it in an
   [Import check (counts only)](https://github.com/Thecimal/quantified-self-mcp/issues/new?template=import_report.yml) issue already helps, and shares no health values.
2. Pick a 7-day window and compare per-day values with the provider's own app:
   steps, sleep, resting heart rate, HRV, weight, workouts.
3. Check the usual suspects: units, time zone and day boundaries, duplicates
   (several sources recording the same thing, or one export repeating a record:
   real Fitbit exports repeat sleep logs), and the HRV statistic: each HRV value
   records `hrv_algorithm` (`sdnn`, `rmssd` or `unknown`, see `read_measurements`);
   check it matches what your provider's field measures.
4. Import the same file again. Nothing should change: the import summary should
   report the records as unchanged rather than updated or added.
5. If you use `--replace`, confirm only the intended days are removed.

Record each result in `docs/compatibility.md`.

## Reporting a problem

If you found a mismatch you can show, open an
[Import problem (sanitized sample)](https://github.com/Thecimal/quantified-self-mcp/issues/new?template=adapter-report.yml) issue. Issues are public, so it shares
values only for the days that differ. **Never attach a full export.**

1. Trim the export to a few days of the affected metric. The sanitizer reads one `.xml`, `.json` or `.csv`
   file; for a `.zip` export (Garmin, Fitbit, Health Connect), extract the file holding the affected metric
   first.
2. Sanitize it:

   ```bash
   # Apple Health
   python scripts/sanitize_export.py export.xml -o sample.xml \
       --types HeartRateVariability --start 2026-01-01 --end 2026-01-07

   # WHOOP / Oura JSON, or CSV
   python scripts/sanitize_export.py whoop.json -o sample.json
   ```

3. Read the result. The script shifts dates, drops device strings, metadata and
   obvious personal fields, and renames sources. It is best effort, not a
   guarantee of anonymity.
4. Import the sanitized sample and confirm the problem still reproduces.

## Open real-data tests

Only Fitbit has an open dataset in its native export format. The Fitbit importer is checked against it in
`tests/test_real_data_pmdata.py`; the data stays outside the repository. See
[Real-data tests](fixtures.md#real-data-tests).

## Fixing a problem (maintainers)

1. Add the sanitized sample to the existing adapter fixtures.
2. Write a test that fails for the reported reason.
3. Fix the adapter until it passes. Change nothing unrelated.
4. Update `docs/compatibility.md` and `CHANGELOG.md`.
