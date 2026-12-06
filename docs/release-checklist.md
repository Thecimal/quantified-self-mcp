# Release checklist

## Before tagging

- [ ] CI and CodeQL green on `main`
- [ ] `pytest` and `ruff check .` pass locally
- [ ] Version bumped consistently in `pyproject.toml`, `server.json`,
      `fastmcp.json`, `smithery.yaml`, `glama.json`
- [ ] `CHANGELOG.md`: Unreleased moved under the new version with a date
- [ ] Tool count in `README.md`, `docs/tools.md`, `llms.txt` matches `server.py`
- [ ] `docs/compatibility.md` has no `TBD` and matches adapters and fixtures
- [ ] `docs/limitations.md` has no `TBD`

## Smoke tests (fresh virtualenv)

- [ ] `pip install .`
- [ ] `quantified-self-init-db --demo`
- [ ] `quantified-self-doctor` reports healthy
- [ ] `uvx quantified-self-mcp` starts and lists tools in an MCP client
- [ ] Backup and restore round trip on the demo database
- [ ] Docker image builds and runs

## Publish

- [ ] `python -m build && twine check dist/*`
- [ ] Tag `vX.Y.Z` and push the tag
- [ ] Publish to PyPI
- [ ] Create the GitHub Release with changelog notes
- [ ] Refresh registry listings (Glama, Smithery, mcpservers.org)

## After release

- [ ] Install from PyPI in a clean environment and rerun the smoke tests
