# Security Readiness Assessment

> **This is an internal engineering readiness assessment. It is not an independent
> audit, an attestation, or a certification.** Quantified Self MCP is not SOC 2,
> HIPAA or HITRUST certified, makes no such claim, and has had no external review.
> The SOC 2 and HIPAA columns say only which criteria or safeguards each control
> area would be relevant to if a deployment ever had to meet them. A single
> open-source, single-user tool is not itself a "covered entity" or "service
> organization"; applicability depends on how someone uses it (see section 4).

Basis: the repository at the time of the audit and remediation pass, including
**uncommitted working-tree changes** (marked *working tree* below) that have tests
but are not released. Severities and statuses are the auditor's judgment, made
without a formal risk assessment. GitHub repository settings were read with the
`gh` CLI on 2026-12-12. Settings outside GitHub (PyPI trusted-publisher
configuration, account 2FA) were not visible and are not assessed.

Status words: **VERIFIED** (implemented and checked by a test or a run),
**PARTIALLY IMPLEMENTED**, **DOCUMENTED ONLY** (written down, not enforced),
**MISSING**, **NOT APPLICABLE**. `[T]` marks a technical control or gap in this
repository; `[O]` marks an organisational responsibility that code cannot supply.

## 1. Control matrix

| Control area | SOC 2 relevance | HIPAA relevance | Current status | Evidence | Gap | Recommended action |
|---|---|---|---|---|---|---|
| Access control | Security (CC6.1, CC6.3): logical access restricted to authorised users | Access control (§164.312(a)): unique user id, authorisation | **PARTIALLY IMPLEMENTED** | stdio trusts the launching process; HTTP binds to loopback by default and warns otherwise (`server.main`, `tests/test_http_transport_exposure.py`); no tool takes a path; new db/backup/export files are `0600` (*working tree*: `logic._create_owner_only`, `tools/health.py: export_health_data_csv`, `db/backup.py`; `tests/test_security_sqlite_hardening.py`, `tests/test_security_mcp_hardening.py`) | [T] no per-tool permission, read-only mode or allowlist (SEC-028); existing files keep old modes; single-user by design, no user identity | Add a read-only mode and tool allowlist; document multi-user use as unsupported |
| Authentication and authorization | CC6.1, CC6.2 | Person or entity authentication (§164.312(d)) | **PARTIALLY IMPLEMENTED** (stdio: relies on the OS process boundary; HTTP: shared bearer token) | SEC-019 and SEC-027 resolved in the working tree: `http_auth.py`, `server._SecuredFastMCP`, `tests/test_http_auth.py`; `Host`/`Origin` allowlist (SEC-026) | [T] one shared token: no user identity, scopes, expiry or rate limit; no per-tool permission (SEC-028); [O] generate, store and rotate the token | Add per-tool permissions; document multi-user use as unsupported |
| Encryption | CC6.1, CC6.7: protection of data at rest and in transit | Encryption addressed under §164.312(a)(2)(iv) and transmission security (§164.312(e)) (both "addressable") | **PARTIALLY IMPLEMENTED**: *optional* at rest, absent by default | `logic._apply_encryption_key`, `HEALTH_DB_PASSPHRASE` + `sqlcipher3-binary`; tests in `tests/test_logic.py`; CSV export always plaintext (`export_health_data_csv`); `docs/limitations.md` | [T] default is plaintext; exports and `*.pre-restore-*` copies are plaintext; passphrase lives in the process environment; HTTP has no TLS; [O] full-disk encryption is the owner's | Make the encryption option discoverable in README; consider encrypted exports; document TLS must come from a proxy |
| Audit logging | CC7.2: monitoring and logging of system activity | Audit controls (§164.312(b)) | **PARTIALLY IMPLEMENTED** | `telemetry.py` records tool name, success, duration, error category, request id only, `0600`, off unless `QS_TOOL_TELEMETRY_PATH` is set; `tests/test_tool_telemetry.py`; `imports` table records each import | [T] no log of what data a client read or changed (SEC-024); no tamper evidence; default off; [O] nobody reviews logs | If audit is required, add an opt-in, content-free access log with argument shape, not values |
| Data integrity | Processing integrity (PI1.x), CC6.1 | Integrity (§164.312(c)) | **PARTIALLY IMPLEMENTED** | parameterised SQL (`logic.py`, `tools/`); value bounds (`logic.validate_metrics`); one transaction per import with rollback on any exception including interrupts (*working tree*: `db/invariant.py: bulk_insert_measurements`, `tests/test_security_import_hardening.py`); per-database import lock (`logic._import_lock`, test with two processes); read-only connections for reads (`tests/test_readonly_access.py`); v7 migration re-runnable (*working tree*, `tests/test_security_sqlite_hardening.py`); backups integrity-checked (`db/backup.py: _check_database`); stale projection rebuilt at initialization (*working tree*, `tests/test_projection_recovery.py`) | [T] no foreign keys, no uniqueness on `measurements`, no start-up integrity check (SEC-022); after a hard kill the projection lags until the next initialization (SEC-002 resolved, see `THREAT_MODEL.md`); `--replace` with an empty file deletes the importer's data (SEC-008) | Refuse empty `--replace` |
| Change management | CC8.1: authorised, tested, approved changes | Evaluation (§164.308(a)(8)) | **PARTIALLY IMPLEMENTED** | `.github/workflows/ci.yml` (ruff, mypy, pytest on 3.10 to 3.13, build, wheel check); repository ruleset on `main` requires a PR and the `test` check, blocks force-push and deletion; PR template with a privacy/security checklist; `CHANGELOG.md` | [O] ruleset requires **0 approving reviews** and admins can always bypass; tags are not protected; no CODEOWNERS | Require review for non-maintainer changes, protect `v*` tags, add CODEOWNERS |
| Risk assessment | CC3.1 to CC3.4 | Risk analysis (§164.308(a)(1)(ii)(A)), required | **DOCUMENTED ONLY** (informal) | `THREAT_MODEL.md` (this pass); internal audit notes; no scoring methodology, no review schedule | [O] no formal, recurring risk analysis; severities are one person's judgment | Adopt a lightweight risk register reviewed each release |
| Incident response | CC7.3 to CC7.5 | Security incident procedures (§164.308(a)(6)) | **DOCUMENTED ONLY** | `INCIDENT_RESPONSE.md`, `SECURITY.md` (private reporting enabled, verified via the GitHub API) | [O] no on-call, never exercised, no breach-notification procedure tied to a legal entity; the tool cannot say what data a client received | Run a tabletop exercise; decide the notification owner if used for others' data |
| Vulnerability management | CC7.1 | Evaluation (§164.308(a)(8)); risk management | **PARTIALLY IMPLEMENTED** | Dependabot weekly for pip and Actions (`.github/dependabot.yml`); Dependabot security updates, secret scanning and push protection enabled; CodeQL on push, PR and weekly (`codeql.yml`); `pip-audit -r requirements.txt` found no known vulnerabilities (run during this pass); no open Dependabot or code-scanning alerts | [T] no scanner in CI, no dependency-review on PRs, no fuzzing; [O] disclosure SLAs are goals, not commitments | Add `pip-audit` and dependency review to CI |
| Backup and recovery | Availability (A1.2, A1.3) | Contingency plan: data backup, disaster recovery (§164.308(a)(7)) | **PARTIALLY IMPLEMENTED** | `db/backup.py` (online-backup API consistent with WAL, integrity check, never overwrites, `0600`, atomic publish, restore keeps previous database and swaps atomically; *working tree* for the atomic swap and `0600`); `tests/test_backup_restore.py`, `tests/test_security_sqlite_hardening.py` | [T] backups are manual, never scheduled; not encrypted unless SQLCipher; restore has not been tested on encrypted databases here; [O] retention and off-site copies are the owner's | Document a backup routine; test encrypted restore |
| Vendor management | CC9.2: third-party risk | Business associate contracts (§164.308(b)), organisational | **NOT APPLICABLE** to the code; **MISSING** as organisation process | The project has no vendors; but a connected cloud AI provider receives tool results (`DATA_FLOW.md`) and PyPI/GitHub host the release | [O] no BAA, no vendor review; the server cannot see which model is attached | If used with regulated data, review the AI provider's terms and use a local model |
| Dependency management | CC7.1, CC8.1 | Risk management | **PARTIALLY IMPLEMENTED** | three runtime dependencies with upper major bounds (`pyproject.toml`); Dependabot; wheel contents checked in CI | [T] no lock file or hash pinning; actions referenced by tag or branch (`pypa/gh-action-pypi-publish@release/v1`); dev dependencies unbounded; no SBOM | Pin actions by SHA, add a lock file for CI, generate an SBOM |
| Privacy and data minimization | Privacy criteria (P1 to P8) are a separate TSC category, not Security | Minimum necessary (§164.502(b)) (a Privacy Rule concept) | **PARTIALLY IMPLEMENTED** | `HEALTH_PRIVATE_FIELDS` redaction in every read path (`privacy.py`, `tests/test_privacy_boundary.py`, `tests/test_workout_privacy.py`); no telemetry of values; local storage | [T] fails open on a typo (SEC-007); metadata leaks (SEC-006/015/016/032); private fields writable (SEC-031); stored free text reaches the model unmarked (SEC-010/033); no tool-level minimisation of what a model may ask for | Fail closed on unknown names; decide metadata policy; label untrusted text |
| Security monitoring | CC7.2 | Information system activity review (§164.308(a)(1)(ii)(D)) | **MISSING** | no alerting, no log shipping, no anomaly detection in the repository; the HTTP transport logs a warning when bound off-loopback | [T][O] a local tool has no operator to monitor it | Document that monitoring is out of scope; offer the opt-in access log above |

## 2. Controls that work, with proof

| Claim | How it was checked |
|---|---|
| No SQL injection through any tool | all values bound; four f-string SQL sites interpolate only constants or validated identifiers; 1,075 hostile tool calls produced no injection and no traceback |
| No tool accepts a path; export names come from validated dates | tool signatures; `tests/test_security_mcp_hardening.py` (symlink and permission tests) |
| Private values never returned | sentinel scans across every tool, resource and alias form; `tests/test_privacy_boundary.py` |
| Interrupted import leaves existing data unchanged (*working tree*) | `test_interrupt_during_the_database_phase_rolls_the_whole_import_back`; the same test fails on the unfixed code |
| Two simultaneous imports do not double data (*working tree*) | multi-process test; fails on the unfixed code |
| Zip bombs refused, non-object records skipped (*working tree*) | `tests/test_security_import_hardening.py` |
| Restore never leaves the database path empty (*working tree*) | `test_a_crash_during_restore_never_leaves_the_database_path_empty` |

## 3. Technical controls versus organisational responsibilities

**Technical (this repository can change them):** per-caller identity for HTTP, a read-only mode, an access log, encryption defaults, projection
verification at start-up, foreign keys and uniqueness, supply-chain pinning,
CI scanning, SBOM and provenance.

**Organisational (code cannot supply them):** a formal risk analysis, a named
incident owner and notification process, access reviews, workforce training,
vendor and business-associate agreements, physical safeguards, full-disk
encryption on the owner's machine, backup retention and off-site storage, and
who is accountable for the project's security. A one-person project holds all
of these in one head.

## 4. HIPAA applicability

HIPAA applies to covered entities and business associates, not to software.
A person tracking their own data with this tool is not subject to it. If a clinic
or coach uses it for patients or clients, the *user* would be responsible for the
Security Rule safeguards, would need a business-associate agreement with any cloud
AI provider, and would find this tool lacking: no per-user identity (one shared HTTP token at most), no per-user
access control, no audit trail of access, optional encryption, no breach tooling.
No statement here, or anywhere in the project, says this tool is HIPAA compliant.

## 5. Overall readiness

For its intended use (one person, stdio, a local or trusted model, full-disk
encryption on) the engineering posture is reasonable for a pre-1.0 project: no
injection or path-traversal findings, private values filtered, imports and
backups designed to fail safe. It is **not ready** for any setting that needs
authenticated or multi-user access, audit evidence, enforced encryption, or
reviewed release controls. Those gaps are in section 1, ordered by the
recommended actions, and none has been independently verified.
