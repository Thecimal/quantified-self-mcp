# Claude Desktop

Start with the [README Quick start](../../README.md#-quick-start): it installs the package and creates a demo
database. This page covers the configuration in detail.

## 1. Get your configuration

```bash
quantified-self-doctor --print-config --db-path ~/quantified-self-demo.db
```

It prints a ready-to-paste entry with the absolute paths for your machine:

```json
{
  "mcpServers": {
    "quantified-self": {
      "command": "/Users/you/.local/bin/quantified-self-mcp",
      "env": { "HEALTH_DB_PATH": "/Users/you/quantified-self-demo.db" }
    }
  }
}
```

Absolute paths matter because desktop apps often do not see your terminal's `PATH`.

`--print-config` requires version 0.13.0 or later. On older releases, write the entry yourself: take `command` from
`which quantified-self-mcp` (Windows: `where quantified-self-mcp`) and set `HEALTH_DB_PATH` to the full path of
your database. In JSON on Windows, write each backslash twice.

## 2. Edit the configuration file

In Claude Desktop, open **Settings → Developer → Edit Config**. That opens the file the app actually reads,
usually:

- **macOS**: `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Windows**: `%APPDATA%\Claude\claude_desktop_config.json`
- **Linux**: `~/.config/Claude/claude_desktop_config.json`

If the file already has an `mcpServers` object, add only the `quantified-self` entry inside it. Do not replace
your other servers.

## 3. Restart and check

Quit Claude Desktop completely (closing the window is not enough) and reopen it. `quantified-self` should be
listed among the connected tools.

## Troubleshooting

- **Server missing or failed:** check that the file is valid JSON and that `command` exists. Claude Desktop's
  MCP logs are reachable from the same Developer settings.
- **Wrong or empty data:** `HEALTH_DB_PATH` must name the database you loaded. Run
  `quantified-self-doctor --db-path <that file>`.

## Alternative: `uvx`, without installing

```json
{
  "mcpServers": {
    "quantified-self": {
      "command": "uvx",
      "args": ["quantified-self-mcp"],
      "env": { "HEALTH_DB_PATH": "~/quantified-self-demo.db" }
    }
  }
}
```

If the app cannot find `uvx`, replace it with the full path from `which uvx`.

## From a source checkout

```bash
git clone https://github.com/Thecimal/quantified-self-mcp.git
cd quantified-self-mcp
python3 -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e .
quantified-self-init-db --demo --db-path ~/quantified-self-demo.db
quantified-self-doctor --print-config --db-path ~/quantified-self-demo.db
```
