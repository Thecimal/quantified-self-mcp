# Fixtures

## Location

`sample_data/` holds synthetic data only. Never commit real health data.

## Demo data

```bash
quantified-self-init-db --demo   # seeds 60 days of synthetic data
```

The values come from `generate_rows(seed=42, days=60)` in `sample_data/generate_sample_data.py`, dated to end
yesterday. Steps, sleep and resting heart rate are present every day; weight, workout minutes, mood and water
have gaps; there is no HRV or heart rate. `--demo` writes only into a new, empty or demo-only database. See
[getting-started.md](getting-started.md) for the per-metric counts, pinned by `tests/test_onboarding_smoke.py`.

## Per-provider fixtures

| Provider            | Fixture file | Ingest command |
|---------------------|--------------|----------------|
| Apple Health        | `sample_data/apple_health_sample.xml` | `quantified-self-init-db <file>.xml` |
| Health Connect      | *inline in `tests/test_health_connect_canonical.py`* (no committed `sample_data` file) | `quantified-self-init-db <file>.json --source health-connect` |
| WHOOP               | `sample_data/whoop_sample.json` | `quantified-self-init-db <file>.json --source whoop` |
| Oura                | *inline in `tests/test_oura_adapter.py`* (no committed `sample_data` file) | `quantified-self-init-db <file>.json --source oura` |
| Google Fit          | *inline in `tests/test_google_fit_adapter.py`* (no committed `sample_data` file) | `quantified-self-init-db <file>.zip --source google-fit` |
| Fitbit              | `sample_data/fitbit_sample.json` | `quantified-self-init-db <file>.json --source fitbit` |
| Garmin              | `sample_data/garmin_sample.json` | `quantified-self-init-db <file>.json --source garmin` |
| Health Auto Export  | `sample_data/health_auto_export_sample.json` | `quantified-self-init-db <file>.json --source health-auto-export` |
| HealthSave          | `sample_data/healthsave_sample.csv` | `quantified-self-init-db <file>.csv --source healthsave` |
| OpenHoop            | `sample_data/openhoop_sample.json` | `quantified-self-init-db <file>.json --source openhoop` |
| CSV (generic)       | `sample_data/health_sample.csv` | `quantified-self-init-db <file>.csv` |

"Inline" fixtures are JSON built directly inside the test function (written to `tmp_path`) rather than a file
checked into `sample_data/`; the adapter and its expected values are exercised exactly the same way, there is
just no standalone file to point to. See [compatibility.md](compatibility.md#evidence) for which test function
to read for each provider.

## Adding or regenerating a fixture

Only two of the files above are generated rather than handwritten: `health_sample.csv` and
`apple_health_sample.xml` come from one seeded random walk in `sample_data/generate_sample_data.py`
(`python sample_data/generate_sample_data.py` regenerates them byte-for-byte identical to what's checked in,
verified by `tests/test_sample_data.py`). Every other fixture in the table above — the per-provider JSON/CSV
files and the inline fixtures built in test functions — is handwritten to match that provider's documented
export shape (WHOOP and Oura from their published API docs, since no public sample export exists for either).
The exception is `openhoop_sample.json`: the unedited output of [OpenHoop](https://github.com/DarioDML/OpenHoop)'s
CLI for its simulated band (`npm run openhoop -- sim --days 9 --db ./demo.db`, then
`npm run openhoop -- export --days --dir ./out --db ./demo.db`). A new run gives new dates and values, so update
`tests/test_openhoop_adapter.py` with it.

To add or change a fixture:

1. For the CSV/Apple Health pair, extend `generate_sample_data.py` and regenerate; for every other provider,
   hand-write JSON/CSV matching the vendor's documented export shape (or extend the inline fixture in the
   relevant test file).
2. Remove or replace any real identifiers — never copy a real export's values into `sample_data/` or a test file.
3. Add or update a test under `tests/` that ingests it and asserts the expected metrics (exact values, not just
   which columns are present).
4. Update [compatibility.md](compatibility.md), including its Evidence section, in the same change.

## Running the tests

```bash
pytest
```

## Real-data tests

Synthetic fixtures only contain what their author thought of. `tests/test_real_data_pmdata.py` runs the Fitbit
importer against [PMData](https://doi.org/10.1145/3339825.3394926) (Thambawita et al., ACM MMSys 2020): real
Fitbit Versa 2 exports from 16 people. Every expected value (daily steps, resting heart rate, sleep hours,
workout minutes, heart rate) is recomputed in the test straight from the raw Fitbit files, independently of the
importer, and one participant is imported end to end into a database.

PMData is **not** in this repository and must not be added: its own `license.txt` says CC BY-NC 4.0 (some
listings say CC BY 4.0), and it is real people's health data. `scripts/fetch_pmdata.py` downloads only the files
the tests read, to `~/.cache/quantified-self-mcp/pmdata` by default, and refuses a destination inside a git
checkout. The tests are skipped unless `QS_PMDATA_DIR` is set, so CI never needs the data:

```bash
python scripts/fetch_pmdata.py                 # add --heart-rate p01 p13 for the heart-rate test (~170 MB)
QS_PMDATA_DIR=~/.cache/quantified-self-mcp/pmdata pytest tests/test_real_data_pmdata.py
```

When real data turns up a problem, fix it and pin it with a *synthetic* test that reproduces the shape (see the
sleep-log tests in `tests/test_fitbit_adapter.py`), so CI covers it without the data.

What PMData has shown so far:

- **Repeated sleep logs.** 63 of 2,064 sleep logs appear twice under one `logId`, identical except for
  Fitbit's rolling `thirtyDayAvgMinutes`. The importer counted both, so 15 of 16 participants had doubled
  nights (one reached 24.4 h). Fixed: a repeated log counts once.
- **Per-log rounding.** Each sleep log was rounded to 0.01 h before adding, so multi-log nights were off by up
  to 0.01 h per log. Fixed.
- **Repeated step minutes.** On 5 participant-days a minute appears twice, sometimes with different counts. A
  device clock change and a re-export look the same in the file, so these are summed as given and left out of
  the exact comparison.
- **Exact matches.** Daily steps (all other days), resting heart rate, workout minutes and heart rate match the
  raw files exactly for every participant.

Only Fitbit has an open dataset in its native export format. For other providers, real exports come from users:
the **Import check** issue template asks for the `--report` summary, which contains counts, never values. A
confirmed mismatch goes in an **Import problem** issue with a sample sanitized by `scripts/sanitize_export.py`;
see [adapter-validation.md](adapter-validation.md).
