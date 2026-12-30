Thanks! That was actually one of the main goals for v0.8.2.

When you run multiple MCP servers together in Claude Desktop, the system prompt overhead from verbose tool docstrings adds up fast. We trimmed unnecessary architectural exposition across all 20 tools while keeping the strict validation rules and safety constraints intact. We even added an automated regression test suite with strict token and character budgets (`test_tool_surface_size.py`) so future tools can't accidentally bloat the prompt surface again.

Glad to hear it's feeling snappier on your setup! If you're enjoying the project, I’d really appreciate a star on GitHub — it helps a lot with visibility: [github.com/Thecimal/quantified-self-mcp](https://github.com/Thecimal/quantified-self-mcp) ⭐
