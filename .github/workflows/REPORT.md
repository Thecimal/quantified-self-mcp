# Node.js 20 deprecation audit — quantified-self-mcp

Scope: `.github/workflows/` (9 files). Nothing committed or pushed — patched files
are provided here for you to apply/commit yourself.

## Method

Every action below was verified against its own upstream repo (cloned locally),
not from memory: I read each action's `action.yml` `runs.using:` field directly
to confirm its actual Node runtime, and resolved every `uses:` ref to a commit
SHA via `git ls-remote --tags` (dereferencing annotated tags with `^{}` where
needed, since an annotated tag's own SHA is a tag object, not a commit, and
GitHub Actions requires a commit SHA).

## Updated actions and verified SHAs

| Workflow(s) | Action | Before | After | Node | Verified commit SHA |
|---|---|---|---|---|---|
| bandit, ci, codeql, gitleaks, publish-mcp, publish (×2), semgrep | `actions/checkout` | `v4` (node20) | `v5.1.0` | 24 | `fbc6f3992d24b796d5a048ff273f7fcc4a7b6c09` |
| ci, publish (×2) | `actions/setup-python` | `v5` (node20) | `v6.3.0` | 24 | `ece7cb06caefa5fff74198d8649806c4678c61a1` |
| codeql (init/autobuild/analyze) | `github/codeql-action/*` | `v4` (unpinned, already node24) | `v4.39.7` (pinned) | 24 | `536ab0cf61cdc964bbc218ac93b5274e7c297b2c` |
| semgrep | `github/codeql-action/upload-sarif` | `v3` (node20) | `v4.39.7` | 24 | `536ab0cf61cdc964bbc218ac93b5274e7c297b2c` |
| gitleaks | `gitleaks/gitleaks-action` | `v2` (node20) | `v3.0.0` | 24 | `e0c47f4f8be36e29cdc102c57e68cb5cbf0e8d1e` |
| osv-scanner (×2 jobs) | `google/osv-scanner-action/.github/workflows/osv-scanner-reusable{,-pr}.yml` | `v1.7.1` (internally pins node20 `actions/checkout@v4.1.1`/`download-artifact@v4`/`upload-artifact@v4.4.3`/`codeql-action@v3.27.5`) | `v2.8.1` (internally pins node24 `checkout@v7.0.1`/`download-artifact@v8.0.2`/`upload-artifact@v7.0.2`/`codeql-action@v4.39.3`) | 24 | `b063649de1d90608953d3544d68935524358a428` |

Note: `github/codeql-action` was already referencing the `v4` moving tag (so
already on Node 24) — the only change there was pinning the moving tag to a
verified commit SHA, same as every other action touched.

## Checked, no change needed

| Action | Why |
|---|---|
| `shundor/python-bandit-scan` | Composite action (`runs.using: composite`), no Node runtime. Already SHA-pinned. |
| `sigstore/cosign-installer@v4.1.4` | Composite/bash action, no Node runtime. Not affected by the Node 20 removal. |
| `pypa/gh-action-pypi-publish@release/v1` | Composite action, no Node runtime. |
| `returntocorp/semgrep-action` | Docker container action, no Node runtime. Already SHA-pinned. |
| `release-drafter/release-drafter@v8` | Already `node24` at the `v8` tag (current head `v8.1.0`). No functional upgrade needed; left as the `v8` moving tag per "avoid unrelated refactoring" — can be pinned to `a8c0645c9a394340fc4c35b945a4c5d227fd82da` on request for SHA-pinning uniformity. |
| `actions/upload-artifact` | **Not used anywhere in this repo's workflows** — item 3 in the original scope doesn't apply here. |

## `osv-scanner.yml` — flagged for visibility

This is the one upgrade that's a major-version bump in the vendor's own
versioning (v1→v2), not just a patch/Node swap, because Google hasn't shipped
a Node-24-compatible v1.x release — v1.9.2 (latest v1 tag) still internally
pins `actions/checkout@v4`, `actions/download-artifact@v4`,
`actions/upload-artifact@v4.4.3`, and `codeql-action/upload-sarif@v3.27.5`,
all Node 20. I compared the `workflow_call` input/output contracts between
v1.7.1 and v2.8.1 directly: every input your workflow doesn't set (`runs-on`,
`checkout-submodules`, `ref`, `export-results`, `matrix-property`) has a
default in v2.8.1, and the ones you do set (`scan-args`) behave identically.
So your `scan-args` usage, SARIF upload behavior, and scheduled/PR trigger
logic are unaffected — but flagging it since it's a larger jump than the
others.

## Preserved (verified unchanged in diff)

- All triggers (`push`, `pull_request`, `schedule`, `workflow_dispatch`, `merge_group`)
- All `permissions:` blocks, including per-job overrides
- All caching/build/test steps in `ci.yml`
- SARIF upload steps/paths (`sarif_file: semgrep.sarif`, CodeQL category)
- Scheduled scan cadences (bandit, codeql, osv-scanner, semgrep crons)
- `osv-scanner.yml`'s custom `scan-args` and `if:` conditions on both jobs
- No secrets added; `GITHUB_TOKEN`, `SEMGREP_APP_TOKEN`, `SEMGREP_DEPLOYMENT_ID` usage untouched
- No `ACTIONS_ALLOW_USE_UNSECURE_NODE_VERSION` introduced anywhere
- No deprecation warnings suppressed

Full diff: see `workflows.diff` in this delivery.

## Validation results

- **YAML syntax**: `python3 -c "import yaml; yaml.safe_load_all(...)"` — all 9 files **OK**.
- **Structural/semantic lint**: ran `actionlint` v1.7.12 (downloaded from its
  official GitHub release) against both the original and patched workflow
  sets — **0 issues in either**, confirming the patch introduces no new lint
  findings and the originals were already clean.
- **Diff review**: `diff -ru` against a fresh clone confirms only `uses:`
  lines changed — no other line in any of the 9 files was touched.

## Remaining warnings / compatibility concerns

- None outstanding for Node 20 specifically — every action in these
  workflows now either runs Node 24 or has no Node runtime at all.
- `osv-scanner-action` v2.8.1 is still a fairly young major version from
  Google; worth keeping an eye on their changelog for a bit after merging,
  though the interface is stable per the comparison above.
- `release-drafter@v8` and the three composite/Docker actions are
  version-tag-pinned rather than SHA-pinned (pre-existing state, out of
  scope since they weren't Node 20 offenders) — say the word if you'd like
  full SHA-pinning uniformity across the whole file set and I'll do that
  pass too.
