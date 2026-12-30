November Recap: 7 releases (`v0.6.0` → `v0.8.4`) and 54 commits on **Quantified Self MCP** 🚀

Quantified Self MCP is an open-source, local-first Model Context Protocol (MCP) server connecting AI assistants to personal health exports in SQLite. Here’s what shipped this month:

### 1. More Health & Wearable Importers
- Oura Ring API v2 (`--source oura`) with device provenance
- Google Fit Takeout (`--source google-fit`) across `.zip`, CSV, and JSON without double-counting
- Direct Apple Health `.zip` streaming (`quantified-self-init-db export.zip`) — no manual extraction of huge XML files

### 2. Canonical Ingestion, Timezones & Provenance
- Validated observation pipelines for Health Connect (`v0.8.3`) and Apple Health (`v0.8.4`)
- Fixed Health Connect midnight UTC drift, per-source sleep/sum conflict detection, and per-metric staleness tracking (`stale_metrics`)

### 3. Privacy, Prompt Efficiency & Deterministic Evals
- Hardened `HEALTH_PRIVATE_FIELDS` across workouts, CSV exports, and status spans, backed by a permission-boundary eval suite
- Trimmed schemas across all 20 MCP tools (`v0.8.2`) with token-budget regression tests
- Threaded device-conflict checks into every `ClaimDecision` so the AI discloses gaps and source switches

### 4. Distribution & Candid Feedback
- Added `--demo` (60-day sample dataset), FastMCP prompts, and automated publishing to PyPI + the Official MCP Registry
- Used direct community feedback in `v0.8.4` to clean up our banner/docs: clarifying local SQLite storage vs. local inference (`LM Studio`/`Ollama` vs. `Claude Desktop`), publishing exact heuristic thresholds, and marking WHOOP v2 as synthetic-tested

Now at 1,500+ passing tests across Python 3.10–3.13 with CI, CodeQL, `ruff`, and `mypy` green.

- GitHub: https://github.com/Thecimal/quantified-self-mcp
- PyPI: https://pypi.org/project/quantified-self-mcp/
- v0.8.4: https://github.com/Thecimal/quantified-self-mcp/releases/tag/v0.8.4

#OpenSource #Python #MCP #ModelContextProtocol #SQLite #QuantifiedSelf #BuildInPublic #LocalFirst
