# Fixtures

## Location

`sample_data/` holds synthetic data only. Never commit real health data.

## Demo data

```bash
quantified-self-init-db --demo   # seeds 60 days of synthetic data
```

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
