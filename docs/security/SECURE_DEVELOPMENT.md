# Secure Development

How security is handled when changing this project. Each statement says what is
enforced by automation, what is a convention, and what is not done. Nothing here
claims a certification; see [`SECURITY_READINESS.md`](SECURITY_READINESS.md).

## Development practices

- **Test on synthetic data only.** Never put real health data, real databases or
  real exports in an issue, a test or a fixture (`CONTRIBUTING.md`, `SECURITY.md`).
  Fixtures live in `sample_data/` and `tests/`.
- **A regression test for every fix** is a project rule (`CONTRIBUTING.md`: add or
  update tests). Security tests are in `tests/test_security_*_hardening.py`,
  `tests/test_privacy_boundary.py`, `tests/test_permission_regressions.py`,
  `tests/test_http_transport_exposure.py` and `tests/test_backup_restore.py`.
- **Keep the invariants.** Writes go through parameterised SQL; no tool takes a
  file path; imports go through the canonical contract in `ingest.py`; every
  tool's output passes through the private-field redaction in `privacy.py`.
- **Do not add a network call.** The server makes none of its own. A change that
  adds one must say so in the changelog and README.
- **Treat file contents as untrusted**, including text fields (source names,
  activity types, notes) that are later returned to an AI client.

## Code review

- `main` is protected by a repository ruleset that requires a pull request and the
  `test` status check, and blocks force-push and deletion. It requires **zero
  approving reviews**, and repository administrators can bypass it. A
  single-maintainer project therefore relies on self-review.
- Reviewers should use the checklist in `.github/PULL_REQUEST_TEMPLATE.md` and ask,
  for any change that touches a tool, an adapter or the database: does it widen
  what a client can read, write or delete? Does it return new free text? Does it
  add a limit or remove one? Is there an adversarial test?

## Security testing

Run before opening a pull request (the same commands CI runs):

```bash
uv lock --check
uv sync --frozen --extra encryption
uv run --no-sync ruff check .
uv run --no-sync mypy .
uv run --no-sync python -m pytest tests/ qs_evidence/tests
```

Use `python -m pytest` for single files (bare `pytest tests/x.py` cannot import
the repository's modules). CI runs the suite on Python 3.11 to 3.14
(`.github/workflows/ci.yml`) and CodeQL runs on every push, pull request and
weekly (`.github/workflows/codeql.yml`).

Not run automatically today: a dependency vulnerability scan in CI, a fuzzing
job, a dependency-review check on pull requests, and any test with a live AI
model for prompt-injection behaviour (the routing tests in
`tests/test_tool_routing.py` need API keys and are skipped without them).
Maintainers can scan locked dependencies by hand with `uv export --frozen --no-dev | pip-audit -r /dev/stdin`.

## Dependency updates

- `pyproject.toml` is the canonical dependency manifest: runtime dependencies
  (`fastmcp`, `pydantic`, `pyyaml`) and optional extras (`encryption`, `sync`)
  keep compatibility ranges so downstream installs remain composable, while
  development tooling lives in `[dependency-groups].dev`.
- `uv.lock` is the tracked, cross-platform lockfile pinning exact versions and
  SHA-256 hashes for runtime, optional, and development dependencies. CI and
  release workflows install with `uv sync --frozen` and enforce `uv lock --check`.
- Dependabot opens weekly update pull requests for Python dependencies and
  GitHub Actions (`.github/dependabot.yml`), and Dependabot security updates and
  secret scanning with push protection are enabled on the repository.
- Review an update's changelog before merging; for `fastmcp` re-run the full
  suite, since tool registration and error masking depend on it.
- Python 3.10 support was dropped after its end of life, so that the patched
  `dnspython` (which requires Python 3.11) can be required.

## Release integrity

What the release workflow (`.github/workflows/publish.yml`) does on a `v*` tag:

1. Checks that the tag equals `v` + the version in `pyproject.toml`
   (`.github/scripts/check_tag_matches_version.py`).
2. Runs the whole CI workflow on the tagged commit and requires it to pass.
3. Builds the wheel and sdist, smoke-tests the exact wheel
   (`tests/test_clean_install_smoke.py`), then publishes to PyPI with
   `pypa/gh-action-pypi-publish` using GitHub OIDC trusted publishing (no PyPI
   token is stored in the repository).
4. Downloads `mcp-publisher`, verifies it with `cosign verify-blob` against its
   release workflow identity, and publishes to the MCP Registry.

Gaps (see the supply-chain findings in the final report): actions are referenced
by tag or branch rather than commit SHA (`pypa/gh-action-pypi-publish@release/v1`
is a moving branch); the build and the publish run in one job that holds the OIDC
token and installs unpinned dev dependencies; no deployment environment with
required reviewers protects the publish job; tags are not protected by a ruleset;
no SBOM or build provenance is generated by this repository's workflows; and
users cannot verify a PyPI file beyond PyPI's own metadata.

Before tagging, follow `docs/release-checklist.md`, and make sure `CHANGELOG.md`
has a "Security" note for any security fix.

## Vulnerability handling

Reports arrive through GitHub private vulnerability reporting (enabled) or the
contact in [`SECURITY.md`](../../SECURITY.md). The maintainer reproduces on
synthetic data, assigns a P0 to P3 severity (as in the internal audit notes),
fixes with a regression test, releases a patch version, and records it in the
changelog and, where warranted, an advisory. For a suspected incident follow
[`INCIDENT_RESPONSE.md`](INCIDENT_RESPONSE.md).

## Secrets

No credentials are needed to build or test. Do not commit `.env` files, tokens,
databases (`*.db`, `data/` are git-ignored) or real exports. GitHub secret
scanning and push protection are enabled; the pre-commit config does not include
a secret scanner.
