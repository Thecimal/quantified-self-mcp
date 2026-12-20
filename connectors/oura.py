"""
Oura Ring (API v2) pull connector.

Streams and what the existing Oura adapter (import_adapters.adapt_oura) maps from them:
  daily_activity  -> steps
  sleep           -> sleep_hours (total_sleep_duration), hrv_ms (average_hrv, RMSSD), resting_heart_rate
                     (lowest_heart_rate); every sleep period of a day counts, as for an imported file
  workout         -> workout_minutes
Oura's daily_sleep and daily_readiness collections hold scores only (no durations, HRV or heart rate), which no
metric in metric_registry represents, so they are not synced: the sleep values come from the `sleep`
collection. The three streams yield disjoint metrics, as base.py requires of streams sharing the "oura" importer.

Authentication: Oura deprecated personal access tokens in December 2025, so the connector uses OAuth2
(authorization code with PKCE) against an API application you register yourself at
https://cloud.ouraring.com/oauth/applications with the redirect URI http://127.0.0.1:8789/callback (Oura
requires an exact match, so the port is fixed; change it with --redirect-port). The client secret and the token
set live in the OS keychain (connectors/credentials.py); the access token is refreshed when it expires. A bearer
token supplied in QS_OURA_TOKEN is used as is and never refreshed or stored.

Incremental window: the cursor is the latest day received. The next sync starts OVERLAP_DAYS before it, because
Oura revises recent days as the ring syncs (today's steps keep growing); re-importing those days is idempotent.
The first sync of a stream looks back `lookback_days` (30 by default).
"""

from __future__ import annotations

import re
import secrets
import sqlite3
import webbrowser
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any
from urllib.parse import urlencode

from connectors import credentials
from connectors.base import (
    AuthError,
    ConnectorError,
    IngestResult,
    LoopbackRedirect,
    RateLimitedError,
    TokenSet,
    build_authorization_url,
    exchange_code,
    ingest_payload,
    make_pkce_pair,
    refresh_tokens,
    user_agent,
)
from connectors.http import HttpResponse, Transport, TransportError, urllib_transport

PROVIDER = "oura"
API_BASE = "https://api.ouraring.com/v2/usercollection"
AUTHORIZE_URL = "https://cloud.ouraring.com/oauth/authorize"
TOKEN_URL = "https://api.ouraring.com/oauth/token"
SCOPES = ("daily", "workout")
STREAMS = ("daily_activity", "sleep", "workout")
DEFAULT_LOOKBACK_DAYS = 30
OVERLAP_DAYS = 2
DEFAULT_REDIRECT_PORT = 8789
MAX_PAGES = 500
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _valid_day(value: Any) -> str | None:
    if isinstance(value, str) and _DAY.match(value):
        try:
            date.fromisoformat(value)
            return value
        except ValueError:
            return None
    return None


class OuraConnector:
    name = PROVIDER
    importer = "oura"
    streams = STREAMS

    def __init__(
        self,
        *,
        transport: Transport | None = None,
        lookback_days: int = DEFAULT_LOOKBACK_DAYS,
        today: Callable[[], date] = date.today,
    ) -> None:
        if lookback_days < 1:
            raise ValueError("lookback_days must be at least 1")
        self._transport: Transport = transport or urllib_transport
        self._lookback_days = lookback_days
        self._today = today
        self._tokens: TokenSet | None = None
        self._tokens_from_env = False
        self._refreshed = False

    # ---- credentials -------------------------------------------------------------------------------------------

    def is_configured(self) -> bool:
        return credentials.credential_location(PROVIDER, "token") is not None

    def _client_credentials(self) -> tuple[str, str] | None:
        client_id = credentials.get_secret(PROVIDER, "client_id")
        client_secret = credentials.get_secret(PROVIDER, "client_secret")
        return (client_id, client_secret) if client_id and client_secret else None

    def authenticate(self) -> None:
        source = credentials.credential_location(PROVIDER, "token")
        stored = credentials.get_secret(PROVIDER, "token")
        if not stored:
            raise AuthError(
                "Oura is not connected: run `quantified-self-sync connect oura` "
                "(or set QS_OURA_TOKEN to a bearer token)"
            )
        self._tokens = TokenSet.from_stored(stored)
        self._tokens_from_env = source == "env"
        if self._tokens.expired():
            self._refresh()

    def _refresh(self) -> None:
        tokens = self._tokens
        if tokens is None or not tokens.refresh_token or self._tokens_from_env:
            raise AuthError("the Oura access token has expired; run `quantified-self-sync connect oura` again")
        client = self._client_credentials()
        if client is None:
            raise AuthError("the Oura client ID/secret are missing, so the token cannot be refreshed; connect again")
        self._tokens = refresh_tokens(
            self._transport,
            TOKEN_URL,
            client_id=client[0],
            client_secret=client[1],
            refresh_token=tokens.refresh_token,
            user_agent=user_agent(),
        )
        self._refreshed = True
        # Oura refresh tokens are single-use: store the new set at once, or the next run could not refresh.
        credentials.set_secret(PROVIDER, "token", self._tokens.to_json())

    # ---- HTTP --------------------------------------------------------------------------------------------------

    def _get(self, url: str) -> HttpResponse:
        if self._tokens is None:
            self.authenticate()
        assert self._tokens is not None
        headers = {
            "Authorization": f"Bearer {self._tokens.access_token}",
            "Accept": "application/json",
            "User-Agent": user_agent(),
        }
        try:
            return self._transport("GET", url, headers)
        except TransportError as exc:
            raise ConnectorError(str(exc)) from None

    def _get_json(self, url: str) -> dict[str, Any]:
        response = self._get(url)
        if response.status == 401 and not self._refreshed and not self._tokens_from_env:
            self._refresh()
            response = self._get(url)
        if response.status == 401:
            raise AuthError("Oura rejected the access token; run `quantified-self-sync connect oura` again")
        if response.status == 403:
            raise AuthError("Oura refused access (scope not granted, or no active Oura Membership)")
        if response.status == 429:
            retry = response.headers.get("retry-after", "").strip()
            hint = f"; retry after {retry} s" if retry.isdigit() else ""
            raise RateLimitedError(f"Oura rate limit reached{hint}")
        if response.status != 200:
            raise ConnectorError(f"Oura API returned HTTP {response.status}")
        try:
            payload = response.json()
        except (ValueError, UnicodeDecodeError):
            raise ConnectorError("Oura API returned a response that is not JSON") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise ConnectorError("Oura API response has no data list")
        return payload

    # ---- sync --------------------------------------------------------------------------------------------------

    def start_date(self, cursor: str | None) -> date:
        today = self._today()
        day = _valid_day(cursor)
        if day is None:
            return today - timedelta(days=self._lookback_days)
        return min(date.fromisoformat(day), today) - timedelta(days=OVERLAP_DAYS)

    def fetch_since(self, stream: str, cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
        if stream not in STREAMS:
            raise ValueError(f"unknown Oura stream {stream!r}")
        today = self._today()
        params = {
            "start_date": self.start_date(cursor).isoformat(),
            "end_date": (today + timedelta(days=1)).isoformat(),
        }
        records: list[dict[str, Any]] = []
        next_token: str | None = None
        for _page in range(MAX_PAGES):
            query = {**params, **({"next_token": next_token} if next_token else {})}
            payload = self._get_json(f"{API_BASE}/{stream}?{urlencode(query)}")
            records.extend(r for r in payload["data"] if isinstance(r, dict))
            token = payload.get("next_token")
            next_token = token if isinstance(token, str) and token else None
            if next_token is None:
                break
        else:
            raise ConnectorError(f"Oura returned more than {MAX_PAGES} pages for {stream}")
        days = [d for d in (_valid_day(r.get("day")) for r in records) if d is not None and d <= today.isoformat()]
        candidates = [d for d in (*days, _valid_day(cursor)) if d is not None]
        return records, max(candidates) if candidates else None

    def ingest_batch(self, conn: sqlite3.Connection, stream: str, raw_records: list[dict[str, Any]]) -> IngestResult:
        return ingest_payload(conn, self.importer, f"oura-api-{stream}.json", {"data": raw_records})

    # ---- connect -----------------------------------------------------------------------------------------------

    def verify(self) -> None:
        """One small authenticated request (yesterday's activity), raising AuthError/ConnectorError on failure."""
        self._tokens = None
        self.authenticate()
        today = self._today()
        query = urlencode({"start_date": (today - timedelta(days=1)).isoformat(), "end_date": today.isoformat()})
        self._get_json(f"{API_BASE}/daily_activity?{query}")

    def connect_oauth(
        self,
        client_id: str,
        client_secret: str,
        *,
        redirect_port: int = DEFAULT_REDIRECT_PORT,
        open_browser: bool = True,
        timeout: float = 300.0,
        out: Callable[[str], None] = print,
    ) -> None:
        """Run the authorization-code + PKCE flow in the browser, then store the client credentials and the token
        set in the keychain and verify them with one request."""
        pkce = make_pkce_pair()
        state = secrets.token_urlsafe(24)
        with LoopbackRedirect(port=redirect_port) as redirect:
            url = build_authorization_url(
                AUTHORIZE_URL,
                client_id=client_id,
                redirect_uri=redirect.redirect_uri,
                scopes=SCOPES,
                state=state,
                code_challenge=pkce.challenge,
            )
            out(f"Open this URL to authorize access to your Oura data (waiting up to {int(timeout)} s):\n{url}")
            if open_browser:
                webbrowser.open(url)
            code = redirect.wait_for_code(state, timeout)
            redirect_uri = redirect.redirect_uri
        tokens = exchange_code(
            self._transport,
            TOKEN_URL,
            client_id=client_id,
            client_secret=client_secret,
            code=code,
            redirect_uri=redirect_uri,
            code_verifier=pkce.verifier,
            user_agent=user_agent(),
        )
        credentials.set_secret(PROVIDER, "client_id", client_id)
        credentials.set_secret(PROVIDER, "client_secret", client_secret)
        credentials.set_secret(PROVIDER, "token", tokens.to_json())
        self.verify()

    def connect_access_token(self, access_token: str) -> None:
        """Store an existing bearer token (no refresh) and verify it."""
        credentials.set_secret(PROVIDER, "token", TokenSet(access_token.strip()).to_json())
        self.verify()

    def disconnect(self) -> list[str]:
        """Delete every keychain entry of this connector; returns the keys removed."""
        return [key for key in ("token", "client_secret", "client_id") if credentials.delete_secret(PROVIDER, key)]
