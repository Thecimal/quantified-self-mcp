# Known limitations

- **Device identity is partial ([Issue #99](https://github.com/Thecimal/quantified-self-mcp/issues/99)).** Only some
  importers record `device_model`. Analytics disclose a change between known models. Only `get_baseline` can filter by
  model (whole days only); no values are corrected or calibrated, and nothing can detect a change involving unknown models. Two units of the same model look
  identical. Health Connect heart rate, resting heart rate and weight do not keep it.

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
- **Live sync covers few sources.** `quantified-self-sync` pulls Oura and receives Apple Health data pushed
  from the phone (Health Auto Export / iOS Shortcuts). Every other source is a batch import: re-run ingest to
  refresh it. The Oura connector is tested against a mocked API only, not a live account.
- **Backups.** Use `quantified-self-backup`; never copy `health.db` while the
  server is running (WAL mode).
- TBD: timezone handling, maximum import size, unsupported Apple Health record
  types, behaviour on duplicate imports.
