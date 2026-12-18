# Known limitations

- **Not medical advice.** Outputs are descriptive statistics, not diagnoses.
- **Claim tiers are heuristics.** The `insufficient`, `suggestive`,
  `detectable_not_meaningful` and `supported` thresholds are not clinically
  validated.
- **Cross-provider comparability.** Metrics computed by different device
  algorithms (HRV, sleep staging, calories) differ systematically.
- **HRV is not normalized.** SDNN and RMSSD are distinct statistics and are not
  interchangeable, and no conversion between them is attempted. Each HRV value
  records its measurement algorithm (`sdnn`, `rmssd` or `unknown`), and the
  analytics refuse (`incompatible_statistics`) to combine values that are not
  one statistic, including `unknown` values from different sources or fields.
  A source priority does not get around this: observations the projection did
  not pick still count.
- **Garmin HRV is mostly unknown.** Garmin's `hrvValue` and `lastNightAvg`
  export fields do not state their statistic, so they are stored as `unknown`
  rather than assumed to be RMSSD; only an `rmssd` field is recorded as RMSSD.
- **Historical HRV is unknown until re-imported.** Values stored before
  algorithm provenance existed are marked `unknown`; re-import each source to
  record the algorithm its fields state. Until then, unknown HRV from several
  sources cannot be analysed together.
- **Private fields.** `HEALTH_PRIVATE_FIELDS` blocks fields from AI queries and
  analytics, but they remain in plaintext in SQLite. The database is not
  encrypted at rest by default; encryption is optional (`HEALTH_DB_PASSPHRASE`
  plus the `sqlcipher3-binary` package), and CSV exports are never encrypted.
- **Local-first is not offline.** Data stays on your disk, but the MCP client
  you connect receives query results. Use a local model for an air-gapped setup.
- **Imports are batch, not live sync.** Re-run ingest to refresh data.
- **Backups.** Use `quantified-self-backup`; never copy `health.db` while the
  server is running (WAL mode).
- TBD: timezone handling, maximum import size, unsupported Apple Health record
  types, behaviour on duplicate imports.
