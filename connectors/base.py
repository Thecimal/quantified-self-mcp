"""
The connector contract, the shared sync runner, and the OAuth2 loopback helper.

A connector (SyncConnector) knows how to authenticate with one provider, fetch one stream's records since a
cursor, and hand a batch to ingest_payload, which loads it through the existing file-import pipeline: the
provider's adapter from import_adapters.ADAPTERS (and so ingest.py's canonical contract), then
init_db.import_adapted (the bounds check, logic.import_measurements under the adapter's importer name, and a row
in `imports`). Deduplication, provenance, source resolution and the evidence layer therefore see synced data
exactly as they see an imported file; nothing in them knows a connector exists. Using the file importer's own
importer name (for Oura, "oura") also means a sync that overlaps an earlier file import replaces or confirms
those rows instead of double-counting them.

run_sync records progress in the sync_state table (db/schema.sql). The cursor only advances after a stream's
batch has been committed. import_measurements commits in its own transaction, so a crash between that commit and
the cursor update re-fetches the same window next time, which re-imports idempotently ("unchanged") rather than
skipping data. Each sync_state write is a single UPSERT, so the row is never half-updated.

Streams of one connector that share an importer must yield disjoint metrics: import_measurements replaces a
(metric, day) for the importer with the batch's rows, so two streams writing the same metric would overwrite
each other.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.parse import parse_qs, urlencode, urlsplit

from connectors.http import HttpResponse, Transport
from import_adapters import ADAPTERS, RowError
from init_db import ImportOutcome, import_adapted

MAX_ERROR_LENGTH = 300


class ConnectorError(RuntimeError):
    """A sync step failed. Messages are written by this package and safe to store in sync_state.last_error: they
    never quote a token, a payload or a health value."""


class AuthError(ConnectorError):
    """The provider is not connected, or rejected the credentials."""


class RateLimitedError(ConnectorError):
    """The provider asked us to slow down (HTTP 429)."""


class PayloadError(ConnectorError):
    """The provider (or webhook client) sent something the adapter cannot read."""


@runtime_checkable
class SyncConnector(Protocol):
    name: str  # provider name; sync_state.provider
    importer: str  # the import_adapters.ADAPTERS key whose adapter parses this connector's raw records
    streams: tuple[str, ...]

    def is_configured(self) -> bool:
        """Whether credentials are available, without contacting the provider."""
        ...

    def authenticate(self) -> None:
        """Make sure a usable credential is at hand (refreshing it if needed). Raises AuthError otherwise."""
        ...

    def fetch_since(self, stream: str, cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
        """Records of `stream` from `cursor` on (None: the connector's first-sync window), and the cursor to
        store once they are committed."""
        ...

    def ingest_batch(self, conn: sqlite3.Connection, stream: str, raw_records: list[dict[str, Any]]) -> IngestResult:
        """Load raw records through the canonical pipeline, normally via ingest_payload."""
        ...


@dataclass(frozen=True)
class IngestResult:
    outcome: ImportOutcome
    latest_day: str | None  # the latest day among the accepted observations


@dataclass(frozen=True)
class StreamResult:
    provider: str
    stream: str
    ok: bool
    fetched: int = 0
    stats: dict[str, Any] | None = None
    cursor: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class SyncState:
    provider: str
    stream: str
    last_cursor: str | None = None
    last_synced_at: str | None = None
    status: str = "idle"
    last_error: str | None = None


# ---- sync_state ------------------------------------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def safe_error(exc: BaseException) -> str:
    """The text recorded for a failure: our own message for a ConnectorError, the class name otherwise (another
    exception's message could quote a value, a path or a header)."""
    text = str(exc) if isinstance(exc, ConnectorError) else f"{type(exc).__name__} during sync"
    return text[:MAX_ERROR_LENGTH]


def get_sync_state(conn: sqlite3.Connection, provider: str, stream: str) -> SyncState:
    row = conn.execute(
        "SELECT last_cursor, last_synced_at, status, last_error FROM sync_state WHERE provider = ? AND stream = ?",
        (provider, stream),
    ).fetchone()
    if row is None:
        return SyncState(provider, stream)
    return SyncState(provider, stream, row[0], row[1], row[2], row[3])


def list_sync_states(conn: sqlite3.Connection) -> list[SyncState]:
    rows = conn.execute(
        "SELECT provider, stream, last_cursor, last_synced_at, status, last_error FROM sync_state "
        "ORDER BY provider, stream"
    ).fetchall()
    return [SyncState(*row) for row in rows]


def mark_running(conn: sqlite3.Connection, provider: str, stream: str) -> None:
    conn.execute(
        "INSERT INTO sync_state (provider, stream, status) VALUES (?, ?, 'running') "
        "ON CONFLICT (provider, stream) DO UPDATE SET status = 'running'",
        (provider, stream),
    )
    conn.commit()


def record_success(conn: sqlite3.Connection, provider: str, stream: str, cursor: str | None) -> None:
    """Advance the cursor (a None cursor keeps the stored one), stamp the time, clear any error."""
    conn.execute(
        "INSERT INTO sync_state (provider, stream, last_cursor, last_synced_at, status, last_error) "
        "VALUES (?, ?, ?, ?, 'ok', NULL) "
        "ON CONFLICT (provider, stream) DO UPDATE SET last_cursor = COALESCE(excluded.last_cursor, last_cursor), "
        "last_synced_at = excluded.last_synced_at, status = 'ok', last_error = NULL",
        (provider, stream, cursor, _now()),
    )
    conn.commit()


def record_failure(conn: sqlite3.Connection, provider: str, stream: str, error: str) -> None:
    """Record a failed attempt without touching the cursor or the last successful sync time."""
    conn.execute(
        "INSERT INTO sync_state (provider, stream, status, last_error) VALUES (?, ?, 'error', ?) "
        "ON CONFLICT (provider, stream) DO UPDATE SET status = 'error', last_error = excluded.last_error",
        (provider, stream, error[:MAX_ERROR_LENGTH]),
    )
    conn.commit()


def reset_sync_state(conn: sqlite3.Connection, provider: str, streams: Sequence[str] | None = None) -> int:
    """Forget the cursors of `provider` (all its streams, or only `streams`), so the next sync starts from the
    connector's first-sync window again. Imported data is not touched."""
    if streams:
        placeholders = ", ".join("?" for _ in streams)
        cursor = conn.execute(
            f"DELETE FROM sync_state WHERE provider = ? AND stream IN ({placeholders})", (provider, *streams)
        )
    else:
        cursor = conn.execute("DELETE FROM sync_state WHERE provider = ?", (provider,))
    conn.commit()
    return cursor.rowcount


# ---- the canonical pipeline ------------------------------------------------------------------------------------------


def ingest_payload(conn: sqlite3.Connection, adapter_name: str, label: str, payload: Any) -> IngestResult:
    """Load one JSON payload through import_adapters.ADAPTERS[adapter_name] and init_db.import_adapted.

    The adapters read files, so the payload is written to `label` (e.g. "oura-api-sleep.json", which is the
    source_file name `imports` records) inside a fresh private temporary directory (0700, the file 0600) and
    removed as soon as it has been parsed. Raises PayloadError for a payload the adapter rejects."""
    if adapter_name not in ADAPTERS:
        raise ValueError(f"unknown adapter {adapter_name!r}")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", label):
        raise ValueError(f"invalid payload label {label!r}")
    with tempfile.TemporaryDirectory(prefix="qs-sync-") as tmp:
        path = Path(tmp) / label
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        try:
            adapted = ADAPTERS[adapter_name](path)
        except RowError as exc:
            raise PayloadError(str(exc).replace(str(path), label)[:MAX_ERROR_LENGTH]) from None
        except SystemExit:  # an adapter's "couldn't read this file" exit
            raise PayloadError(f"the {adapter_name} adapter could not read the payload") from None
        outcome = import_adapted(conn, adapter_name, path, adapted)
    days = [record.timestamp[:10] for record in adapted.canonical_records]
    return IngestResult(outcome, max(days) if days else None)


def run_sync(
    conn: sqlite3.Connection, connector: SyncConnector, streams: Sequence[str] | None = None
) -> list[StreamResult]:
    """Sync each of `streams` (default: all of the connector's) incrementally from its stored cursor.

    One stream failing is recorded in sync_state and does not stop the others; an authentication failure stops
    the run before any stream starts (it would fail every one of them the same way)."""
    selected = list(streams or connector.streams)
    unknown = [s for s in selected if s not in connector.streams]
    if unknown:
        raise ValueError(f"{connector.name} has no stream(s) {unknown}; available: {', '.join(connector.streams)}")
    connector.authenticate()
    results: list[StreamResult] = []
    for stream in selected:
        state = get_sync_state(conn, connector.name, stream)
        mark_running(conn, connector.name, stream)
        try:
            records, next_cursor = connector.fetch_since(stream, state.last_cursor)
            stats = connector.ingest_batch(conn, stream, records).outcome.stats if records else None
            record_success(conn, connector.name, stream, next_cursor)
        except Exception as exc:
            error = safe_error(exc)
            record_failure(conn, connector.name, stream, error)
            results.append(StreamResult(connector.name, stream, ok=False, error=error))
            continue
        results.append(
            StreamResult(
                connector.name,
                stream,
                ok=True,
                fetched=len(records),
                stats=stats,
                cursor=next_cursor or state.last_cursor,
            )
        )
    return results


# ---- OAuth2 authorization code + PKCE over a loopback redirect -------------------------------------------------------
#
# RFC 8252 (native apps) with RFC 7636 (PKCE): the CLI opens the provider's consent page in the browser and
# listens on 127.0.0.1 for the redirect carrying the authorization code. Only the loopback interface is bound, the
# state parameter is checked in constant time, and the page served back never echoes the query string.
# Providers that require an exactly registered redirect URI need a fixed port (pass it as `port`); port 0 picks
# an ephemeral one for providers that accept any loopback port.


class OAuthError(ConnectorError):
    """The authorization flow failed or was refused."""


@dataclass(frozen=True)
class PkcePair:
    verifier: str
    challenge: str


def make_pkce_pair() -> PkcePair:
    """A random code_verifier (86 URL-safe characters, inside RFC 7636's 43-128) and its S256 code_challenge."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return PkcePair(verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii"))


def build_authorization_url(
    authorize_url: str,
    *,
    client_id: str,
    redirect_uri: str,
    scopes: Sequence[str],
    state: str,
    code_challenge: str,
) -> str:
    query = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": " ".join(scopes),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{authorize_url}?{urlencode(query)}"


_DONE_PAGE = (
    b"<!doctype html><title>quantified-self-sync</title>"
    b"<p>Authorization received. You can close this window and return to the terminal.</p>"
)
_FAILED_PAGE = b"<!doctype html><title>quantified-self-sync</title><p>Authorization failed. See the terminal.</p>"


class _CallbackHandler(BaseHTTPRequestHandler):
    server: _LoopbackServer

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        if parts.path != self.server.callback_path:
            self.send_error(404)
            return
        params = {k: v[0] for k, v in parse_qs(parts.query).items() if v}
        self.server.result = params
        ok = "code" in params and "error" not in params
        self.send_response(200 if ok else 400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(_DONE_PAGE if ok else _FAILED_PAGE)

    def log_message(self, format: str, *args: Any) -> None:
        return  # the request line carries the authorization code: never log it


class _LoopbackServer(HTTPServer):
    callback_path = "/callback"
    result: dict[str, str] | None = None


class LoopbackRedirect:
    """Context manager: listen on http://127.0.0.1:<port>/callback for one OAuth2 redirect."""

    def __init__(self, port: int = 0, host: str = "127.0.0.1") -> None:
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("the OAuth2 redirect listener only binds a loopback address")
        self._server = _LoopbackServer((host, port), _CallbackHandler)
        self.redirect_uri = f"http://{host}:{self._server.server_address[1]}{_LoopbackServer.callback_path}"

    def __enter__(self) -> LoopbackRedirect:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.server_close()

    def wait_for_code(self, expected_state: str, timeout: float = 300.0) -> str:
        """Serve requests until the redirect arrives (or `timeout` seconds pass) and return its code. Raises
        OAuthError on a refusal, a state mismatch (possible CSRF) or a timeout."""
        deadline = time.monotonic() + timeout
        while self._server.result is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OAuthError("timed out waiting for the authorization redirect")
            self._server.timeout = remaining
            self._server.handle_request()
        params = self._server.result
        if "error" in params:
            reason = re.sub(r"[^a-z_]", "", params["error"].lower())[:64] or "unknown"
            raise OAuthError(f"authorization was refused ({reason})")
        if not hmac.compare_digest(params.get("state", "").encode(), expected_state.encode()):
            raise OAuthError("the authorization redirect carried the wrong state; possible CSRF, aborting")
        code = params.get("code", "")
        if not code:
            raise OAuthError("the authorization redirect carried no code")
        return code


@dataclass(frozen=True)
class TokenSet:
    access_token: str
    refresh_token: str | None = None
    expires_at: float | None = None  # epoch seconds

    def to_json(self) -> str:
        return json.dumps(
            {"access_token": self.access_token, "refresh_token": self.refresh_token, "expires_at": self.expires_at}
        )

    @classmethod
    def from_stored(cls, value: str) -> TokenSet:
        """A keychain entry (this class's JSON) or a bare bearer token (e.g. from an environment variable)."""
        value = value.strip()
        if value.startswith("{"):
            try:
                data = json.loads(value)
                return cls(str(data["access_token"]), data.get("refresh_token"), data.get("expires_at"))
            except (ValueError, KeyError, TypeError):
                raise AuthError("the stored token is unreadable; connect again") from None
        return cls(value)

    def expired(self, now: float | None = None, skew_s: float = 120.0) -> bool:
        return self.expires_at is not None and (now if now is not None else time.time()) >= self.expires_at - skew_s


def _token_request(transport: Transport, token_url: str, form: dict[str, str], user_agent: str, what: str) -> TokenSet:
    response: HttpResponse = transport(
        "POST",
        token_url,
        {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": user_agent,
        },
        urlencode(form).encode("utf-8"),
    )
    if response.status != 200:
        raise AuthError(f"{what} failed (HTTP {response.status})")
    try:
        data = response.json()
        access = data["access_token"]
    except (ValueError, KeyError, TypeError):
        raise AuthError(f"{what} returned an unreadable response") from None
    expires_in = data.get("expires_in")
    expires_at = time.time() + float(expires_in) if isinstance(expires_in, (int, float)) else None
    refresh = data.get("refresh_token")
    return TokenSet(str(access), str(refresh) if refresh else None, expires_at)


def exchange_code(
    transport: Transport,
    token_url: str,
    *,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    user_agent: str,
) -> TokenSet:
    return _token_request(
        transport,
        token_url,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "client_secret": client_secret,
            "code_verifier": code_verifier,
        },
        user_agent,
        "exchanging the authorization code",
    )


def refresh_tokens(
    transport: Transport, token_url: str, *, client_id: str, client_secret: str, refresh_token: str, user_agent: str
) -> TokenSet:
    return _token_request(
        transport,
        token_url,
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
        },
        user_agent,
        "refreshing the access token",
    )


def user_agent() -> str:
    """Identifies the client to providers (Oura requires one). Carries no user or machine information."""
    try:
        from importlib.metadata import version

        return f"quantified-self-mcp/{version('quantified-self-mcp')}"
    except Exception:
        return "quantified-self-mcp/dev"
