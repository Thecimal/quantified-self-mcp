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

| Provider       | Fixture file | Ingest command |
|----------------|--------------|----------------|
| Apple Health   | TBD          | `quantified-self-init-db <file>.xml` |
| WHOOP          | TBD          | `quantified-self-init-db <file>.json --source whoop` |
| Oura           | TBD          | `quantified-self-init-db <file>.json --source oura` |
| Health Connect | TBD          | `quantified-self-init-db <file>.zip` |
| CSV            | TBD          | `quantified-self-init-db <file>.csv` |

## Adding or regenerating a fixture

1. Generate it with a seeded, deterministic script (TBD: path under `scripts/`).
2. Remove or replace any real identifiers.
3. Add a test under `tests/` that ingests it and asserts the expected metrics.
4. Update [compatibility.md](compatibility.md).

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
