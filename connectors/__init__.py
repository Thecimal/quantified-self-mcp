"""
Live sync connectors
====================
Pull (or, for the Apple Health webhook, receive) health data from a provider and load it through the same
canonical pipeline a file import uses: the provider's adapter in import_adapters.py, ingest.py's contract, and
init_db.import_adapted (logic.import_measurements plus a row in `imports`). Storage and analytics stay in the
local SQLite database; credentials stay in the OS keychain (connectors/credentials.py), never in the database.

Nothing here is imported by the MCP server (server.py): only the quantified-self-sync CLI (sync_cli.py) talks
to a provider's API, and only when it is run.

The registry maps a connector name to "module:attribute" and imports it on first use, so importing this package
stays cheap and free of import cycles. Add a connector by writing one module (see docs/adding-a-connector.md)
and one line in _BUILTIN.
"""

from __future__ import annotations

import importlib
from typing import Any

_BUILTIN: dict[str, str] = {
    "oura": "connectors.oura:OuraConnector",
}


def list_connectors() -> list[str]:
    """Names of the pull connectors `quantified-self-sync sync` knows, sorted."""
    return sorted(_BUILTIN)


def get_connector(name: str, **kwargs: Any) -> Any:
    """Instantiate the connector registered as `name`, passing kwargs to its constructor. Raises ValueError,
    listing the known names, for an unknown one."""
    target = _BUILTIN.get(name)
    if target is None:
        raise ValueError(f"unknown connector {name!r}; available: {', '.join(list_connectors())}")
    module_name, _, attribute = target.partition(":")
    factory = getattr(importlib.import_module(module_name), attribute)
    return factory(**kwargs)
