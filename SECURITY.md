# Security Policy

## Supported Versions

Quantified Self MCP is pre-1.0 and maintained by one person. Security fixes are
provided for the latest release only.

If you are using an older version, please upgrade to the latest release before
reporting an issue whenever possible.

| Version | Supported |
| --- | --- |
| Latest release (currently 0.9.x) | Yes |
| Older releases | Best effort, no commitment |

## Reporting a Vulnerability

Please do **not** report security vulnerabilities through public GitHub issues.

If you discover a security vulnerability, please use GitHub's private
vulnerability reporting for this repository (Security tab → "Report a
vulnerability"). It is enabled on `Thecimal/quantified-self-mcp`.

If private reporting is not available, contact the project maintainer privately
at `behnoud.mhm@gmail.com`.

Please include:

- A description of the vulnerability.
- Steps to reproduce it.
- Potential impact.
- A proof of concept, if safe to provide.
- Suggested mitigation, if available.

## Please Do Not Include

Do not publicly share:

- Real user health data.
- Personal SQLite databases.
- API keys or access tokens.
- Passwords.
- Private keys.
- Personally identifiable information.
- Sensitive production data.

If a proof of concept requires sensitive data, use synthetic or anonymized data
whenever possible.

## Scope

Security issues may include:

- Unauthorized access to local data.
- Path traversal vulnerabilities.
- SQL injection.
- Unsafe database access.
- Accidental data modification.
- Information disclosure.
- Credential exposure.
- Unsafe MCP tool behavior.
- Unexpected network communication.
- Dependency vulnerabilities with meaningful impact on users.

## Response Process

After receiving a valid vulnerability report, the maintainer will make a
reasonable effort to:

1. Confirm receipt of the report within 48 hours.
2. Investigate the vulnerability and assess its impact.
3. Determine severity and affected versions.
4. Develop, review, and test a fix or workaround.
5. Release a patch release and publish a security advisory.

The timelines above are goals for a single maintainer, not contractual
commitments, and there is no bug bounty.

## Disclosure

Please give the maintainer a reasonable chance to release a fix before you
disclose a vulnerability publicly. When a fix ships, it is noted in
[`CHANGELOG.md`](CHANGELOG.md) and, where the impact justifies it, in a GitHub
security advisory.

## Security Update Policy

- Fixes go into a new patch release of the latest version, published to PyPI.
  Nothing is back-ported to older releases.
- To receive fixes, upgrade the package (`pip install -U quantified-self-mcp`, or
  `uvx` which resolves the latest release) and restart your MCP client.
- Watch the repository's releases and [`CHANGELOG.md`](CHANGELOG.md) for security
  notes. There is no automatic update mechanism and no notification channel
  beyond GitHub itself.
- The dependency ranges in `pyproject.toml` are open-ended within a major
  version, so `pip install -U` also picks up security fixes in `fastmcp` and
  `pydantic`.

## What This Project Does and Does Not Protect

This is a local, single-user tool. These statements describe what the code does
today; see [`docs/security/THREAT_MODEL.md`](docs/security/THREAT_MODEL.md) and
[`docs/security/DATA_FLOW.md`](docs/security/DATA_FLOW.md) for the evidence.

- **Storage is local, inference may not be.** The server makes no model calls of
  its own, but every tool result is delivered to whichever AI client you connect.
  If that client uses a cloud model, the data it returns goes to that provider.
- **Encryption at rest is optional and off by default.** `health.db` is a plain
  SQLite file unless you set `HEALTH_DB_PASSPHRASE` *and* install the optional
  `sqlcipher3-binary` package (`pip install quantified-self-mcp[encryption]`), in
  which case the database, its write-ahead log and backups made with
  `quantified-self-backup` are encrypted. CSV files written by
  `export_health_data_csv` are always plaintext. Full-disk encryption of your
  machine is the baseline recommendation.
- **File permissions.** Databases, backups and exports created by current
  releases are owner-only (`0600`). Files created by earlier releases keep the
  permissions they have; restrict them yourself if the machine is shared.
- **`HEALTH_PRIVATE_FIELDS` is a filter on what tools return**, not a security
  boundary. Private values stay in the database in plaintext, and some metadata
  about private rows (for example when they were logged) can still be visible to
  a connected client. The write tools can still write or clear private metrics.
- **An invalid `HEALTH_PRIVATE_FIELDS` prevents start-up.** Every name must be a
  metric the server knows (names are case-sensitive and comma-separated). An
  unknown name, such as `weight` for `weight_kg`, stops the server with an error
  naming it and listing the valid names, before any tool call is accepted.
  Earlier releases logged a warning, ignored the name and kept running with that
  metric exposed.
- **The default transport is stdio**, which trusts the process that launched the
  server. There is no per-tool permission system.
- **The HTTP transport requires a bearer token** and starts only with
  `--transport http` (or when you run `server:app` or `fastmcp run` yourself).
  Every request needs `Authorization: Bearer <HEALTH_HTTP_BEARER_TOKEN>`. It is
  one shared token: whoever holds it can use every tool, including writes and
  exports. The server does not provide TLS.
- **The HTTP transport validates `Host` and `Origin`** to stop DNS rebinding,
  where a web page makes your browser call the local server under the attacker's
  hostname. A request gets HTTP 403 unless its `Host` is `localhost`,
  `127.0.0.1`, `::1`, the platform-assigned `<FLY_APP_NAME>.fly.dev` on Fly.io
  (Manufact), or a name listed in `HEALTH_HTTP_ALLOWED_HOSTS`, and unless
  any `Origin` header it carries exactly matches (scheme, host and port) an entry
  in `HEALTH_HTTP_ALLOWED_ORIGINS`. No origin is trusted by default, wildcards are
  refused, and an invalid entry stops the HTTP server from starting. A request
  with no `Origin` (what non-browser MCP clients send) is accepted.
  These checks do not identify the caller; the bearer token does. If you bind to
  a non-loopback address (`FASTMCP_HOST`), you must list the name clients use in
  `HEALTH_HTTP_ALLOWED_HOSTS`, and you should put a TLS-terminating proxy in
  front, because the token and your data otherwise cross the network
  unencrypted. A trusted origin can reach the server from a browser, so list only
  pages you control.
- **Live sync (`quantified-self-sync`, optional) is the only code that makes
  outbound requests.** `connect oura` and `sync` call Oura's API over HTTPS
  (redirects are not followed, so a token is never re-sent elsewhere). The MCP
  server never imports this code. OAuth tokens, the Oura client secret and the
  webhook token are kept in the OS keychain through `keyring`, or read from
  `QS_*` environment variables on headless machines. They are never written to
  `health.db`, a file, a scheduled-job definition, or `sync_state.last_error`.
  A keychain backend that stores secrets in a plaintext file is refused.
- **The Apple Health webhook receiver (`quantified-self-sync listen`) accepts
  writes from anyone who holds its bearer token.** It binds `127.0.0.1` by
  default, checks the token in constant time before reading the body, caps the
  body size (16 MiB by default) and answers with counts only. It speaks plain
  HTTP: bound to a LAN address with `--host`, the token and the health data
  cross that network unencrypted unless the network encrypts them (for example
  Tailscale) or a TLS proxy is in front. Rotate the token with
  `connect listen --rotate` if it may have leaked.
- **Imported files are untrusted input.** Text inside them (source names,
  activity types, notes) is stored and later returned to your AI client, where it
  could be read as an instruction (prompt injection). Import only exports you
  trust.
- **A compromised user account or operating system defeats everything here.**
  Anything that can run as you can read the database, the passphrase in your
  environment, and your backups.

No certification or compliance claim is made. This project is not SOC 2, HIPAA
or HITRUST certified and has not been independently audited; see
[`docs/security/SECURITY_READINESS.md`](docs/security/SECURITY_READINESS.md) for
an internal self-assessment.

## Related Documents

- [`docs/security/THREAT_MODEL.md`](docs/security/THREAT_MODEL.md)
- [`docs/security/DATA_FLOW.md`](docs/security/DATA_FLOW.md)
- [`docs/security/INCIDENT_RESPONSE.md`](docs/security/INCIDENT_RESPONSE.md)
- [`docs/security/SECURE_DEVELOPMENT.md`](docs/security/SECURE_DEVELOPMENT.md)
- [`docs/security/SECURITY_READINESS.md`](docs/security/SECURITY_READINESS.md)
