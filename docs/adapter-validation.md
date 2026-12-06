# Adapter validation

We validate importers against real exports and fix **only demonstrated
compatibility problems**. A fix needs a reproducing sample and a failing test.

## Validating your own export

For each provider you use (Apple Health, WHOOP, Oura, Health Connect, CSV):

1. Import into a scratch database and run `quantified-self-doctor`.
2. Pick a 7-day window and compare per-day values with the provider's own app:
   steps, sleep, resting heart rate, HRV, weight, workouts.
3. Check the usual suspects: units, time zone and day boundaries, duplicates
   when several sources record the same thing, and HRV statistic (SDNN vs
   RMSSD).
4. Import the same file again. Nothing should change: the import summary should
   report the records as unchanged rather than updated or added.
5. If you use `--replace`, confirm only the intended days are removed.

Record each result in `docs/compatibility.md`.

## Reporting a problem

Open an "Adapter / import report" issue. **Never attach a full export.**

1. Trim the export to a few days of the affected metric.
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

## Fixing a problem (maintainers)

1. Add the sanitized sample to the existing adapter fixtures.
2. Write a test that fails for the reported reason.
3. Fix the adapter until it passes. Change nothing unrelated.
4. Update `docs/compatibility.md` and `CHANGELOG.md`.
