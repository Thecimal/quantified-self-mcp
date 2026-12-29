# Incident Response

This is a practical guide for a single maintainer and for users of a local,
single-user tool. It is not a certified process and no one is on call. There is
no central service, so most incidents are either (a) a vulnerability in this
code, (b) a compromised release or dependency, or (c) a user's own machine or
data being exposed.

Terms: the **database** is `health.db` (plus `-wal`/`-shm`), **backups** are files
from `quantified-self-backup create`, **exports** are CSV files written by
`export_health_data_csv` to `exports/` beside the database.

## 1. Identifying an incident

| Signal | Likely meaning | Where to look |
| --- | --- | --- |
| A private vulnerability report (GitHub advisory or the contact in [`SECURITY.md`](../../SECURITY.md)) | Code vulnerability | the report |
| A PyPI release you did not publish, or a tag/release you did not create | Release pipeline or maintainer-account compromise | PyPI release history, GitHub Actions runs of `publish.yml`, repository audit log |
| A Dependabot, `pip-audit` or CodeQL alert on a runtime dependency (`fastmcp`, `pydantic`, `pyyaml`) | Vulnerable dependency | GitHub Security tab |
| `get_data_status` reports `IMPORT_FAILED`, an import row stays `running`, or numbers look wrong | Interrupted or corrupt import; see "Recovery" | `get_import_status`, `get_data_status` |
| Unexpected files in `exports/`, a database or backup readable by other accounts, a database in a synced folder | Local data exposure | `ls -l` of the data directory |
| An unexpected listener on the HTTP port, or `Rejected an unauthenticated HTTP request` in stderr | Unwanted HTTP exposure or someone probing it | `ss -ltnp`, the server's stderr |
| Tool-call telemetry showing calls you did not make (only if `QS_TOOL_TELEMETRY_PATH` was set) | A client or another local process is driving the server | the telemetry file (tool name, success, duration only; it records no arguments or data) |

The project keeps no record of which health data was returned to a client. After
an incident you can establish *that* tools were called (telemetry, only if it was
enabled) but not *what* they returned.

## 2. Initial containment

Do the first items immediately; do not wait to understand the cause.

1. **Stop the server.** Quit the MCP client that launched it, or stop the HTTP
   process. Stopping is safe: writes are transactional.
2. **Cut exposure.** If the HTTP transport was reachable, stop it, replace `HEALTH_HTTP_BEARER_TOKEN` before any restart, unset `PORT`
   and `FASTMCP_HOST`. Disconnect the machine from the network if remote access is
   suspected.
3. **Preserve evidence before changing anything.** Copy the data directory
   (`health.db`, `-wal`, `-shm`, `exports/`, telemetry file, stderr logs) to a
   private location. Copying `health.db` alone while the server runs loses data;
   stop it first or use `quantified-self-backup create`.
4. **Tighten permissions** on anything readable by others:
   `chmod 600 health.db* exports/*` and `chmod 700` on their directories.
5. **Pause synchronisation** of the data directory (iCloud Drive, Dropbox,
   Syncthing) if it is inside a synced folder, and review what has already
   synced and to which devices.
6. **Do not delete the database** to "clean up". It is the only copy of the data
   unless a backup exists.

## 3. Health-data exposure assessment

Answer these questions and write the answers down; they decide notification
duties and who must be told.

1. **What was exposed?** The database (all metrics, including those listed in
   `HEALTH_PRIVATE_FIELDS`, which are stored in plaintext), backups, CSV exports
   (private columns are blank in exports), or only tool results returned to a
   client?
2. **Was it encrypted?** Only if `HEALTH_DB_PASSPHRASE` was set with
   `sqlcipher3-binary` installed is the database, WAL and backups encrypted. CSV
   exports are never encrypted. If the passphrase was in the same environment as
   the attacker, treat the database as exposed.
3. **Who could read it, and for how long?** Another local account, a sync
   provider, a cloud LLM provider (tool results sent to a cloud model are outside
   this project's control), or a network client of the HTTP transport.
4. **Which period of data?** Use the date range of `get_data_status` coverage and
   file modification times.
5. **Is it identifiable?** Imported file names are stored in `imports.source_file`
   and returned by `get_import_status`; they may contain a name.

Record the findings with timestamps. This tool does not log what a client
received, so say plainly in the record when that cannot be determined.

## 4. Credentials and secrets

This project stores no accounts or API keys of its own. Rotate only what applies:

| Item | When to rotate | How |
| --- | --- | --- |
| `HEALTH_DB_PASSPHRASE` | The environment, shell history, client config file or process list may have exposed it | Create a new encrypted backup under a new passphrase (restore the data into a new database created with the new passphrase), then securely delete the old database and backups |
| AI client API keys | The client's config was exposed | Revoke in the provider's console |
| PyPI trusted-publisher configuration / maintainer PyPI account | A malicious release was published, or the maintainer account is suspected | Remove the trusted publisher, rotate account credentials and 2FA, review the project's collaborators on PyPI |
| GitHub account, personal access tokens, repository secrets | Maintainer-account or pipeline compromise | Revoke tokens, review the audit log and `Settings → Actions` |

The publish workflows use GitHub OIDC (`id-token: write`) rather than a stored PyPI
token, so there is no long-lived publish secret in the repository to rotate. The
PyPI-side trusted-publisher setting is outside the repository and must be checked
there.

## 5. Specific scenarios

**A vulnerability in this code is reported or found.** Confirm and reproduce it
on synthetic data only, assess severity, develop a fix with a regression test,
release a patch version, then publish the advisory and a changelog note. Ask the
reporter to hold disclosure until the release is out.

**A malicious or broken release was published.** Yank it on PyPI immediately
(`pip install` then skips it), publish a fixed higher version, publish an
advisory naming the affected versions, and tell users to `pip install -U` and to
treat any machine that ran it as exposed (section 3). Check the GitHub Actions
run that built it.

**An import failed or was interrupted.** The importer records the run in
`imports`; `get_import_status` shows `failed` or a stale `running`. Releases that
include the interrupt-safety fix (see `CHANGELOG.md`, "Security") roll back an
interrupted import so existing data is unchanged; earlier releases could commit a
partial import when interrupted with Ctrl-C. Re-run the import: an identical file
reports its rows as `unchanged` and rebuilds the daily projection if it had
fallen behind. For a plaintext database you can also run
`sqlite3 health.db "PRAGMA integrity_check"`.

**The database is damaged or lost.** Restore from a backup with
`quantified-self-backup restore <file>`. It validates the backup first, refuses
while another program has the database open, and keeps the previous database
beside it as `health.db.pre-restore-<timestamp>`. Those copies are plaintext
health data: delete them when no longer needed.

## 6. Recovery

1. Fix the cause (patch, permissions, removed exposure).
2. Verify the data: `get_data_status` and `get_import_status` through your client
   (`quantified-self-doctor` only checks that the environment and database open),
   `PRAGMA integrity_check` for a plaintext database, and compare counts with a backup.
3. Restore from the last good backup if verification fails (above).
4. Resume the client only after the fix is in place; re-enable synchronisation
   last.
5. Take a fresh backup (`quantified-self-backup create`) and store it somewhere
   with the same or better protection than the database.

## 7. Notification considerations

This is general information, not legal advice. None of it is a statement that
this project is subject to, or compliant with, any regulation.

- **You are the data owner.** For personal use there is typically no one to
  notify other than yourself, but check whether a cloud AI provider received the
  data and what their retention terms are.
- **If you run this for other people** (a clinic, a coaching business, a family
  member's data), you may be handling regulated health information and may have
  notification duties under laws that apply to you (for example HIPAA in the US
  if you are a covered entity or business associate, or GDPR in the EU/UK). This
  project provides no business-associate agreement, no audit trail of data
  access and no multi-user access control. Decide with qualified advice whether
  it is an appropriate tool for that purpose at all.
- **Users of a released version** should be told through a GitHub security
  advisory and the changelog when a vulnerability or compromised release could
  have exposed their data.
- Keep a written timeline of discovery, containment and notification decisions.

## 8. Post-incident review

Within about two weeks, record: what happened and when, how it was detected, what
was exposed (section 3), what contained it, and what failed. Then:

- add a regression test for any code defect (project rule, see
  [`SECURE_DEVELOPMENT.md`](SECURE_DEVELOPMENT.md));
- update [`THREAT_MODEL.md`](THREAT_MODEL.md) and the findings in
  [`SECURITY_READINESS.md`](SECURITY_READINESS.md) if the incident revealed a new
  risk or invalidated a claim;
- publish what users need to know in the advisory and changelog;
- keep the timeline with the project's private records.

## 9. Limits of this document

It was written from the repository's code and configuration, not from operating
the project through a real incident. There is no on-call rota, no monitoring
service and no forensic tooling in the repository.
