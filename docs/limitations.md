# Known limitations

- **Not medical advice.** Outputs are descriptive statistics, not diagnoses.
- **Claim tiers are heuristics.** The `insufficient`, `suggestive`,
  `detectable_not_meaningful` and `supported` thresholds are not clinically
  validated.
- **Cross-provider comparability.** Metrics computed by different device
  algorithms (HRV, sleep staging, calories) differ systematically.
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
