# Adding a Sync Connector

A connector pulls one provider's data into the local database through the **existing** import pipeline. You write
one module in `connectors/`, register it, and add mocked tests. You never touch the database layer, the projection
or the analytics: synced records reach them the same way an imported file does.

## How data flows

```
provider API ──fetch_since()──▶ raw records ──ingest_batch()──▶ import_adapters.ADAPTERS[<importer>]
                                                                 │  (ingest.py canonical contract)
                                                                 ▼
                                         init_db.import_adapted ─▶ measurements / daily_metrics / imports
```

`connectors.base.run_sync` drives it per stream: read the cursor from `sync_state`, call `fetch_since`, hand
the records to `ingest_batch`, and advance the cursor only after the batch is committed. Re-importing a window
is idempotent, so overlapping fetches are safe and encouraged.

## 1. Make sure an adapter exists

The connector does **not** parse provider data itself. It passes raw records to an adapter in
`import_adapters.py`. If the provider already has one (Oura, WHOOP, Garmin, Fitbit, Health Auto Export), reuse it
and use its key as your connector's `importer`. That way a sync and an earlier file import of the same source
dedupe against each other instead of double-counting. If there is no adapter yet, add one first, following the
module docstring in `import_adapters.py`, with its own fixture tests.

## 2. Write the connector (one file)

```python
# connectors/example.py
from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import urlencode

from connectors import credentials
from connectors.base import AuthError, ConnectorError, ingest_payload, user_agent
from connectors.http import urllib_transport

API = "https://api.example-provider.com/v1"


class ExampleConnector:
    name = "example"          # sync_state.provider, CLI name
    importer = "example"      # the import_adapters.ADAPTERS key of this provider's adapter
    streams = ("recovery", "sleep")   # each stream must map to different metrics

    def __init__(self, *, transport=None, lookback_days=30, today=date.today):
        self._transport = transport or urllib_transport
        self._lookback_days = lookback_days
        self._today = today
        self._token = None

    def is_configured(self):
        return credentials.credential_location(self.name, "token") is not None

    def authenticate(self):
        self._token = credentials.get_secret(self.name, "token")
        if not self._token:
            raise AuthError("Example is not connected: set QS_EXAMPLE_TOKEN or run connect")

    def fetch_since(self, stream, cursor):
        start = date.fromisoformat(cursor) - timedelta(days=2) if cursor else self._today() - timedelta(
            days=self._lookback_days
        )
        url = f"{API}/{stream}?{urlencode({'start': start.isoformat()})}"
        response = self._transport(
            "GET", url, {"Authorization": f"Bearer {self._token}", "User-Agent": user_agent()}
        )
        if response.status != 200:
            raise ConnectorError(f"Example API returned HTTP {response.status}")  # never include the token
        records = response.json()["records"]
        days = [r["day"] for r in records]
        return records, max(days) if days else cursor

    def ingest_batch(self, conn, stream, raw_records):
        # Shape the payload the way the adapter reads a file of this provider's data.
        return ingest_payload(conn, self.importer, f"example-api-{stream}.json", {"records": raw_records})
```

Then register it in `connectors/__init__.py`:

```python
_BUILTIN = {
    "oura": "connectors.oura:OuraConnector",
    "example": "connectors.example:ExampleConnector",
}
```

`quantified-self-sync sync --source example` and the scheduled job now pick it up.

### Rules

- **Credentials** go through `connectors.credentials` only (keychain, or `QS_<PROVIDER>_<KEY>` environment
  variables). Never write a token to the database, a file, a log line or an exception message.
- **Errors** you raise should be `ConnectorError` / `AuthError` / `RateLimitedError` with a message you wrote:
  it is stored in `sync_state.last_error`. Any other exception is recorded by class name only.
- **HTTP** goes through a `Transport` passed to the constructor (default `urllib_transport`: HTTPS only, no
  redirects, size-capped). That keeps tests offline and adds no dependency.
- **OAuth2 providers** (Strava, WHOOP, Withings, Dexcom, Polar) can use `connectors.base`:
  `make_pkce_pair`, `build_authorization_url`, `LoopbackRedirect` (binds `127.0.0.1` only; pass a fixed
  `port` if the provider requires an exactly registered redirect URI), `exchange_code` and `refresh_tokens`.
  Store the resulting `TokenSet.to_json()` with `credentials.set_secret`. If the provider rotates refresh tokens,
  store the new set immediately. `connectors/oura.py` is a complete example.
- **Streams** that share an importer must produce disjoint metrics. `import_measurements` replaces a
  (metric, day) with the batch's rows, so two streams writing the same metric would overwrite each other.
- **Cursors**: return the latest point you have *fully* received. Re-fetch a small overlap if the provider revises
  recent data.

## 3. Test it with mocked HTTP

Never call the real API in tests. Pass a fake transport and an in-memory keychain, then assert on the database. The
fixtures in `tests/test_sync_connectors.py` (`keychain`, `no_network`, `conn`, `FakeOura`) show the pattern:

```python
from connectors.base import get_sync_state, run_sync
from connectors.http import HttpResponse
from connectors.example import ExampleConnector


def test_example_sync_is_incremental(conn, monkeypatch):
    monkeypatch.setenv("QS_EXAMPLE_TOKEN", "test-token")
    seen = []

    def transport(method, url, headers, body=None):
        seen.append(url)
        return HttpResponse(200, b'{"records": [...]}')

    (result,) = run_sync(conn, ExampleConnector(transport=transport), ["recovery"])
    assert result.ok and result.stats["added"] > 0
    assert get_sync_state(conn, "example", "recovery").last_cursor == "2026-03-09"
    (again,) = run_sync(conn, ExampleConnector(transport=transport), ["recovery"])
    assert again.stats["added"] == 0  # idempotent
```

Cover at least: the first-sync window, the incremental start from the cursor, idempotent re-sync, pagination if
the API pages, an auth failure, and that no token ends up in `sync_state.last_error`.
