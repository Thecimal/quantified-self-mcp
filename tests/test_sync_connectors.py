"""
Live sync (connectors/, sync_cli.py): sync_state bookkeeping, the Oura v2 connector, the Apple Health webhook
receiver, OAuth2 PKCE loopback, credentials and the native scheduler.

No test reaches the network: Oura is a fake Transport, the keychain is an in-memory stand-in, and an autouse
guard fails any socket connect to a non-loopback address. Every synced record is checked in the database it was
loaded into, through the same tables a file import writes.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import plistlib
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import types
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

import sync_cli
from connectors import credentials, get_connector, list_connectors
from connectors import schedule as scheduling
from connectors.base import (
    AuthError,
    ConnectorError,
    LoopbackRedirect,
    OAuthError,
    TokenSet,
    get_sync_state,
    list_sync_states,
    make_pkce_pair,
    mark_running,
    record_failure,
    record_success,
    reset_sync_state,
    run_sync,
)
from connectors.http import HttpResponse
from connectors.listen import make_server
from connectors.oura import API_BASE, TOKEN_URL, OuraConnector
from init_db import init_health_db
from logic import SCHEMA_VERSION, connect_writable, ensure_schema

REPO = Path(__file__).resolve().parent.parent
TODAY = date(2026, 3, 10)
LISTEN_TOKEN = "listen-token-" + "x" * 32
REAL_LOAD_KEYRING = credentials._load_keyring


# ---- isolation -------------------------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    real_connect = socket.socket.connect

    def guarded(self, address):
        host = address[0] if isinstance(address, tuple) else None
        if host is not None and host not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError(f"test tried to reach the network: {host}")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)


class MemoryKeyring:
    def __init__(self):
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service, username):
        return self.store.get((service, username))

    def set_password(self, service, username, password):
        self.store[(service, username)] = password

    def delete_password(self, service, username):
        del self.store[(service, username)]


@pytest.fixture(autouse=True)
def keychain(monkeypatch):
    backend = MemoryKeyring()
    monkeypatch.setattr(credentials, "_load_keyring", lambda: backend)
    for name in ("QS_OURA_TOKEN", "QS_OURA_CLIENT_ID", "QS_OURA_CLIENT_SECRET", "QS_LISTEN_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return backend


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "health.db"
    conn = connect_writable(path)
    ensure_schema(conn)
    conn.close()
    return path


@pytest.fixture
def conn(db_path):
    c = connect_writable(db_path)
    yield c
    c.close()


def _count(conn, sql, *params):
    return conn.execute(sql, params).fetchone()[0]


# ---- schema ----------------------------------------------------------------------------------------------------------


def test_sync_state_table_has_the_specified_shape(conn):
    info = list(conn.execute("PRAGMA table_info(sync_state)"))
    columns = {row[1]: row for row in info}
    assert list(columns) == ["provider", "stream", "last_cursor", "last_synced_at", "status", "last_error"]
    assert columns["provider"][3] == 1 and columns["stream"][3] == 1  # NOT NULL
    assert columns["status"][3] == 1 and columns["status"][4] == "'idle'"
    assert [row[1] for row in sorted(info, key=lambda r: r[5]) if row[5]] == ["provider", "stream"]
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 12


def test_sync_state_migration_is_idempotent_and_keeps_rows(conn):
    record_success(conn, "oura", "sleep", "2026-03-01")
    ensure_schema(conn)
    ensure_schema(conn)
    assert get_sync_state(conn, "oura", "sleep").last_cursor == "2026-03-01"


def test_sync_state_rejects_an_unknown_status(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO sync_state (provider, stream, status) VALUES ('x', 'y', 'bogus')")


# ---- sync_state bookkeeping ------------------------------------------------------------------------------------------


def test_cursor_creation_incremental_update_and_error_recording(conn):
    assert get_sync_state(conn, "oura", "sleep").status == "idle"
    mark_running(conn, "oura", "sleep")
    assert get_sync_state(conn, "oura", "sleep").status == "running"

    record_success(conn, "oura", "sleep", "2026-03-01")
    first = get_sync_state(conn, "oura", "sleep")
    assert (first.status, first.last_cursor, first.last_error) == ("ok", "2026-03-01", None)
    assert first.last_synced_at is not None

    record_success(conn, "oura", "sleep", "2026-03-05")
    assert get_sync_state(conn, "oura", "sleep").last_cursor == "2026-03-05"
    record_success(conn, "oura", "sleep", None)  # nothing new: the cursor stays
    assert get_sync_state(conn, "oura", "sleep").last_cursor == "2026-03-05"

    synced_at = get_sync_state(conn, "oura", "sleep").last_synced_at
    record_failure(conn, "oura", "sleep", "Oura API returned HTTP 500" + "!" * 1000)
    failed = get_sync_state(conn, "oura", "sleep")
    assert failed.status == "error" and failed.last_error.startswith("Oura API returned HTTP 500")
    assert len(failed.last_error) <= 300
    assert (failed.last_cursor, failed.last_synced_at) == ("2026-03-05", synced_at)  # a failure moves nothing

    record_success(conn, "oura", "sleep", "2026-03-06")
    assert get_sync_state(conn, "oura", "sleep").last_error is None
    assert reset_sync_state(conn, "oura") == 1
    assert list_sync_states(conn) == []


class StubConnector:
    """A connector whose streams fail on demand, for the runner's error handling."""

    name = "stub"
    importer = "oura"
    streams = ("good", "broken", "leaky")

    def is_configured(self):
        return True

    def authenticate(self):
        pass

    def fetch_since(self, stream, cursor):
        if stream == "broken":
            raise ConnectorError("upstream said no")
        if stream == "leaky":
            raise ValueError("steps=12345 for 2026-03-01")  # not ours: its message must not be stored
        return [], "2026-03-02"

    def ingest_batch(self, conn, stream, raw_records):
        raise AssertionError("no records, so nothing to ingest")


def test_one_failing_stream_is_recorded_and_the_others_still_run(conn):
    results = {r.stream: r for r in run_sync(conn, StubConnector())}
    assert results["good"].ok and results["good"].cursor == "2026-03-02"
    assert not results["broken"].ok and results["broken"].error == "upstream said no"
    assert get_sync_state(conn, "stub", "broken").last_error == "upstream said no"
    leaky = get_sync_state(conn, "stub", "leaky")
    assert leaky.status == "error" and leaky.last_error == "ValueError during sync"
    assert get_sync_state(conn, "stub", "good").status == "ok"


def test_unknown_stream_is_refused_before_anything_runs(conn):
    with pytest.raises(ValueError, match="no stream"):
        run_sync(conn, StubConnector(), ["nope"])
    assert list_sync_states(conn) == []


# ---- Oura ------------------------------------------------------------------------------------------------------------


def _activity(day, steps):
    return {"id": f"act-{day}", "day": day, "steps": steps, "score": 80}


def _sleep(day, hours, hrv=50.0, lowest=52):
    return {
        "id": f"sleep-{day}",
        "day": day,
        "type": "long_sleep",
        "total_sleep_duration": int(hours * 3600),
        "average_hrv": hrv,
        "lowest_heart_rate": lowest,
    }


class FakeOura:
    """Serves /v2/usercollection/<stream> from in-memory records, honouring start_date/end_date and splitting
    responses into pages of page_size records with next_token, plus the OAuth token endpoint."""

    def __init__(self, records=None, page_size=100):
        self.records: dict[str, list[dict]] = records or {}
        self.page_size = page_size
        self.calls: list[tuple[str, str, dict, bytes | None]] = []
        self.status_queue: list[int] = []  # statuses to return (once each) before serving normally
        self.token_responses: list[dict] = []
        self.valid_tokens = {"access-1"}

    def __call__(self, method, url, headers, body=None):
        self.calls.append((method, url, dict(headers), body))
        if url == TOKEN_URL:
            data = self.token_responses.pop(0)
            self.valid_tokens.add(data["access_token"])
            return HttpResponse(200, json.dumps(data).encode())
        if self.status_queue:
            return HttpResponse(self.status_queue.pop(0), b"{}", {"retry-after": "60"})
        if headers.get("Authorization", "").removeprefix("Bearer ") not in self.valid_tokens:
            return HttpResponse(401, b'{"detail": "unauthorized"}')
        parts = urlsplit(url)
        stream = parts.path.rsplit("/", 1)[-1]
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        window = [r for r in self.records.get(stream, []) if query["start_date"] <= r["day"] < query["end_date"]]
        offset = int(query.get("next_token", "0"))
        page = window[offset : offset + self.page_size]
        more = offset + self.page_size < len(window)
        payload = {"data": page, "next_token": str(offset + self.page_size) if more else None}
        return HttpResponse(200, json.dumps(payload).encode())

    def data_calls(self, stream=None):
        return [
            {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            for _, url, _, _ in self.calls
            if url.startswith(API_BASE) and (stream is None or urlsplit(url).path.endswith("/" + stream))
        ]


def _oura(fake, **kwargs):
    return OuraConnector(transport=fake, today=lambda: TODAY, **kwargs)


def _store_tokens(keychain, access="access-1", refresh="refresh-1", expires_at=None):
    tokens = TokenSet(access, refresh, expires_at or time.time() + 3600)
    keychain.set_password(credentials.SERVICE_NAME, "oura:token", tokens.to_json())
    keychain.set_password(credentials.SERVICE_NAME, "oura:client_id", "client-abc")
    keychain.set_password(credentials.SERVICE_NAME, "oura:client_secret", "secret-xyz")


def _steps(conn, day):
    row = conn.execute("SELECT value FROM daily_metrics WHERE metric = 'steps' AND date = ?", (day,)).fetchone()
    return None if row is None else row[0]


def test_oura_is_registered():
    assert "oura" in list_connectors()
    assert isinstance(get_connector("oura", transport=FakeOura()), OuraConnector)
    with pytest.raises(ValueError, match="unknown connector"):
        get_connector("strava")


def test_oura_first_sync_loads_through_the_canonical_pipeline(conn, keychain):
    _store_tokens(keychain)
    fake = FakeOura(
        {
            "daily_activity": [_activity("2026-03-08", 9000), _activity("2026-03-09", 11000)],
            "sleep": [_sleep("2026-03-09", 7.5, hrv=61.2, lowest=51)],
        }
    )
    results = {r.stream: r for r in run_sync(conn, _oura(fake), ["daily_activity", "sleep"])}

    assert results["daily_activity"].ok and results["daily_activity"].fetched == 2
    assert results["daily_activity"].stats["added"] == 2
    first = fake.data_calls("daily_activity")[0]
    assert first == {"start_date": "2026-02-08", "end_date": "2026-03-11"}  # 30-day first-sync window
    _, _, headers, _ = fake.calls[0]
    assert headers["Authorization"] == "Bearer access-1" and headers["User-Agent"].startswith("quantified-self-mcp/")

    # The importer, provenance, projection and audit rows are the same ones a file import writes.
    assert _count(conn, "SELECT COUNT(*) FROM measurements WHERE importer = 'oura' AND source = 'Oura'") == 5
    assert _steps(conn, "2026-03-09") == 11000
    hrv = conn.execute("SELECT value, hrv_algorithm FROM daily_metrics WHERE metric = 'hrv_ms'").fetchone()
    assert tuple(hrv) == (61.2, "rmssd")
    imports = conn.execute("SELECT importer, source_file, status FROM imports ORDER BY id").fetchall()
    assert [tuple(r) for r in imports] == [
        ("oura", "oura-api-daily_activity.json", "succeeded"),
        ("oura", "oura-api-sleep.json", "succeeded"),
    ]
    assert get_sync_state(conn, "oura", "daily_activity").last_cursor == "2026-03-09"
    assert get_sync_state(conn, "oura", "sleep").last_cursor == "2026-03-09"


def test_oura_next_sync_is_incremental_and_idempotent(conn, keychain):
    _store_tokens(keychain)
    fake = FakeOura({"daily_activity": [_activity("2026-03-01", 5000), _activity("2026-03-09", 11000)]})
    connector = _oura(fake)
    run_sync(conn, connector, ["daily_activity"])
    rows_after_first = _count(conn, "SELECT COUNT(*) FROM measurements")

    # Same data again: starts OVERLAP_DAYS before the cursor, changes nothing, double-counts nothing.
    (again,) = run_sync(conn, connector, ["daily_activity"])
    assert fake.data_calls("daily_activity")[-1]["start_date"] == "2026-03-07"
    assert again.fetched == 1 and again.stats["unchanged"] == 1 and again.stats["added"] == 0
    assert _count(conn, "SELECT COUNT(*) FROM measurements") == rows_after_first
    assert _steps(conn, "2026-03-09") == 11000

    # Oura revises the latest day and a new day appears: one update, one addition.
    fake.records["daily_activity"] = [_activity("2026-03-09", 12500), _activity("2026-03-10", 800)]
    (third,) = run_sync(conn, connector, ["daily_activity"])
    assert (third.stats["updated"], third.stats["added"]) == (1, 1)
    assert _steps(conn, "2026-03-09") == 12500 and _steps(conn, "2026-03-01") == 5000
    assert get_sync_state(conn, "oura", "daily_activity").last_cursor == "2026-03-10"


def test_oura_sync_after_a_file_import_does_not_double_count(conn, db_path, keychain, tmp_path):
    records = [_activity("2026-03-05", 7000), _sleep("2026-03-05", 8.0)]
    export = tmp_path / "oura.json"
    export.write_text(json.dumps(records), encoding="utf-8")
    init_health_db(export, db_path, replace=False, source="oura")
    _store_tokens(keychain)
    fake = FakeOura({"daily_activity": [records[0]], "sleep": [records[1]]})
    results = run_sync(conn, _oura(fake), ["daily_activity", "sleep"])
    assert all(r.ok and r.stats["added"] == 0 and r.stats["updated"] == 0 for r in results)
    assert _steps(conn, "2026-03-05") == 7000


def test_oura_follows_pagination(conn, keychain):
    _store_tokens(keychain)
    days = [f"2026-03-0{i}" for i in range(1, 10)]
    fake = FakeOura({"daily_activity": [_activity(d, 1000 + i) for i, d in enumerate(days)]}, page_size=4)
    (result,) = run_sync(conn, _oura(fake), ["daily_activity"])
    assert result.fetched == 9 and len(fake.data_calls()) == 3
    assert [c.get("next_token") for c in fake.data_calls()] == [None, "4", "8"]


def test_oura_refreshes_an_expired_token_and_stores_the_rotated_one(conn, keychain):
    _store_tokens(keychain, access="old", refresh="refresh-1", expires_at=time.time() - 10)
    fake = FakeOura({"daily_activity": [_activity("2026-03-09", 4000)]})
    fake.token_responses.append({"access_token": "access-2", "refresh_token": "refresh-2", "expires_in": 3600})
    (result,) = run_sync(conn, _oura(fake), ["daily_activity"])
    assert result.ok
    method, url, _, body = fake.calls[0]
    form = parse_qs(body.decode())
    assert (method, url) == ("POST", TOKEN_URL)
    assert form["grant_type"] == ["refresh_token"] and form["refresh_token"] == ["refresh-1"]
    stored = TokenSet.from_stored(keychain.get_password(credentials.SERVICE_NAME, "oura:token"))
    assert (stored.access_token, stored.refresh_token) == ("access-2", "refresh-2")


def test_oura_retries_once_after_a_401_with_a_refreshed_token(conn, keychain):
    _store_tokens(keychain, access="revoked")
    fake = FakeOura({"sleep": [_sleep("2026-03-09", 6.0)]})
    fake.token_responses.append({"access_token": "access-3", "refresh_token": "refresh-3", "expires_in": 3600})
    (result,) = run_sync(conn, _oura(fake), ["sleep"])
    assert result.ok and result.fetched == 1


def test_oura_failures_are_recorded_without_the_token(conn, keychain, monkeypatch):
    monkeypatch.setenv("QS_OURA_TOKEN", "env-token-not-valid")  # env tokens are used as is, never refreshed
    fake = FakeOura({"daily_activity": [_activity("2026-03-09", 4000)]})
    (rejected,) = run_sync(conn, _oura(fake), ["daily_activity"])
    assert not rejected.ok and "rejected the access token" in rejected.error
    assert not any(url == TOKEN_URL for _, url, _, _ in fake.calls)

    fake.valid_tokens.add("env-token-not-valid")
    fake.status_queue = [429]
    (limited,) = run_sync(conn, _oura(fake), ["daily_activity"])
    assert limited.error == "Oura rate limit reached; retry after 60 s"
    stored = get_sync_state(conn, "oura", "daily_activity").last_error
    assert "env-token" not in stored and "Bearer" not in stored


def test_oura_without_credentials_stops_before_any_request(conn):
    fake = FakeOura()
    with pytest.raises(AuthError, match="not connected"):
        run_sync(conn, _oura(fake))
    assert fake.calls == [] and list_sync_states(conn) == []


# ---- OAuth2 PKCE loopback --------------------------------------------------------------------------------------------


def _browser_follows(url_holder, code="code-123", state=None):
    """Play the browser: wait for the authorization URL, then hit the loopback redirect."""

    def run():
        while not url_holder:
            time.sleep(0.01)
        query = {k: v[0] for k, v in parse_qs(urlsplit(url_holder[0]).query).items()}
        redirect = urlsplit(query["redirect_uri"])
        c = http.client.HTTPConnection(redirect.hostname, redirect.port, timeout=5)
        c.request("GET", f"{redirect.path}?code={code}&state={state or query['state']}")
        c.getresponse().read()
        c.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_pkce_pair_matches_rfc_7636():
    pair = make_pkce_pair()
    assert 43 <= len(pair.verifier) <= 128
    expected = base64.urlsafe_b64encode(hashlib.sha256(pair.verifier.encode()).digest()).rstrip(b"=").decode()
    assert pair.challenge == expected


def test_loopback_redirect_rejects_a_wrong_state():
    with LoopbackRedirect(port=0) as redirect:
        url = [f"https://auth.example/authorize?redirect_uri={redirect.redirect_uri}&state=expected"]
        _browser_follows(url, state="forged")
        with pytest.raises(OAuthError, match="wrong state"):
            redirect.wait_for_code("expected", timeout=5)


def test_loopback_redirect_only_binds_loopback():
    with pytest.raises(ValueError):
        LoopbackRedirect(host="0.0.0.0")


def test_connect_oauth_runs_pkce_and_stores_tokens_in_the_keychain(keychain):
    fake = FakeOura({"daily_activity": []})
    fake.token_responses.append({"access_token": "access-9", "refresh_token": "refresh-9", "expires_in": 3600})
    urls: list[str] = []

    def capture(text):
        urls.extend(line for line in text.splitlines() if line.startswith("https://"))

    thread = _browser_follows(urls)
    _oura(fake).connect_oauth("client-abc", "secret-xyz", redirect_port=0, open_browser=False, out=capture)
    thread.join(5)

    auth_query = {k: v[0] for k, v in parse_qs(urlsplit(urls[0]).query).items()}
    assert auth_query["code_challenge_method"] == "S256" and auth_query["scope"] == "daily workout"
    assert auth_query["redirect_uri"].startswith("http://127.0.0.1:")
    token_call = next(c for c in fake.calls if c[1] == TOKEN_URL)
    form = {k: v[0] for k, v in parse_qs(token_call[3].decode()).items()}
    verifier_challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest())
    assert verifier_challenge.rstrip(b"=").decode() == auth_query["code_challenge"]
    assert form["code"] == "code-123" and form["redirect_uri"] == auth_query["redirect_uri"]
    stored = {user: value for (_, user), value in keychain.store.items()}
    assert TokenSet.from_stored(stored["oura:token"]).access_token == "access-9"
    assert stored["oura:client_secret"] == "secret-xyz"


# ---- credentials -----------------------------------------------------------------------------------------------------


def test_environment_variable_wins_over_the_keychain(keychain, monkeypatch):
    keychain.set_password(credentials.SERVICE_NAME, "oura:token", "from-keychain")
    assert credentials.get_secret("oura") == "from-keychain"
    assert credentials.credential_location("oura") == "keychain"
    monkeypatch.setenv("QS_OURA_TOKEN", "from-env")
    assert credentials.get_secret("oura") == "from-env"
    assert credentials.credential_location("oura") == "env"
    assert credentials.env_var("listen") == "QS_LISTEN_TOKEN"


def test_without_keyring_storing_fails_with_the_env_alternative(monkeypatch):
    monkeypatch.setattr(credentials, "_load_keyring", lambda: None)
    with pytest.raises(credentials.CredentialError, match="QS_OURA_TOKEN") as excinfo:
        credentials.set_secret("oura", "token", "s3cret-value")
    assert "s3cret-value" not in str(excinfo.value)
    assert credentials.get_secret("oura") is None


def test_a_backend_that_cannot_hold_secrets_counts_as_no_keychain(monkeypatch):
    fail_backend = type("Keyring", (), {"__module__": "keyring.backends.fail"})
    monkeypatch.setitem(sys.modules, "keyring", types.SimpleNamespace(get_keyring=fail_backend))
    assert REAL_LOAD_KEYRING() is None


def test_a_plaintext_keyring_backend_is_refused(monkeypatch):
    class PlaintextKeyring:
        pass

    monkeypatch.setitem(sys.modules, "keyring", types.SimpleNamespace(get_keyring=PlaintextKeyring))
    with pytest.raises(credentials.CredentialError, match="plaintext"):
        REAL_LOAD_KEYRING()


# ---- Apple Health webhook receiver -----------------------------------------------------------------------------------


@pytest.fixture
def listener(db_path):
    server = make_server("127.0.0.1", 0, db_path=db_path, token=LISTEN_TOKEN, max_body_bytes=64 * 1024)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def _request(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        c.request(method, path, body=body, headers=headers or {})
        response = c.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        c.close()


def _post(port, payload, token=LISTEN_TOKEN, content_type="application/json"):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    headers = {"Content-Type": content_type}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return _request(port, "POST", "/ingest/apple-health", body, headers)


SAMPLE_HAE = json.loads((REPO / "sample_data" / "health_auto_export_sample.json").read_text(encoding="utf-8"))


def test_health_endpoint_reports_ok_and_nothing_else(listener):
    status, _, body = _request(listener, "GET", "/health")
    assert status == 200 and json.loads(body) == {"status": "ok"}


@pytest.mark.parametrize("token", [None, "wrong-token-" + "y" * 32, ""])
def test_ingest_without_the_right_bearer_token_is_401_and_writes_nothing(listener, conn, token):
    status, headers, _ = _post(listener, SAMPLE_HAE, token=token)
    assert status == 401 and headers["WWW-Authenticate"].startswith("Bearer")
    assert _count(conn, "SELECT COUNT(*) FROM measurements") == 0
    assert list_sync_states(conn) == []


def test_payload_size_guard(listener, conn):
    oversized = b'{"data": {"metrics": []}, "pad": "' + b"x" * (65 * 1024) + b'"}'
    status, _, body = _post(listener, oversized)
    assert status == 413 and json.loads(body)["max_bytes"] == 64 * 1024
    assert _count(conn, "SELECT COUNT(*) FROM imports") == 0


def test_payload_must_be_a_json_object(listener):
    assert _post(listener, b"{not json")[0] == 400
    assert _post(listener, [1, 2, 3])[0] == 400
    assert _post(listener, SAMPLE_HAE, content_type="text/plain")[0] == 415
    assert _request(listener, "GET", "/ingest/apple-health")[0] == 405
    assert _request(listener, "GET", "/elsewhere")[0] == 404


def test_successful_ingest_loads_into_sqlite_and_updates_sync_state(listener, conn):
    status, _, body = _post(listener, SAMPLE_HAE)
    result = json.loads(body)
    assert status == 200 and result["status"] == "ok" and result["added"] > 0
    assert b"8640" not in body  # counts only: no health value is echoed back
    rows = conn.execute(
        "SELECT importer, source FROM measurements WHERE metric = 'steps' AND timestamp LIKE '2026-03-01%'"
    ).fetchall()
    assert {tuple(r) for r in rows} == {("health-auto-export", "Apple Watch")}
    steps = conn.execute("SELECT value FROM daily_metrics WHERE metric = 'steps' AND date = '2026-03-01'")
    assert steps.fetchone()[0] == 8640
    state = get_sync_state(conn, "apple-health", "health-auto-export")
    assert (state.status, state.last_cursor) == ("ok", "2026-03-01")
    assert conn.execute("SELECT source_file FROM imports").fetchone()[0] == "health-auto-export-webhook.json"

    # The phone re-sends the same day: nothing changes.
    again = json.loads(_post(listener, SAMPLE_HAE)[2])
    assert again["added"] == 0 and again["updated"] == 0 and again["unchanged"] == result["added"]


def test_a_payload_without_supported_data_is_422_and_recorded(listener, conn):
    status, _, _ = _post(listener, {"data": {"metrics": []}})
    assert status == 422
    state = get_sync_state(conn, "apple-health", "health-auto-export")
    assert state.status == "error" and "Health Auto Export" in state.last_error


def test_listener_refuses_a_short_token(db_path):
    with pytest.raises(ValueError, match="at least"):
        make_server("127.0.0.1", 0, db_path=db_path, token="short")


# ---- scheduler -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text, seconds", [("30m", 1800), ("6h", 21600), ("1d", 86400), (" 2 h ", 7200)])
def test_parse_interval(text, seconds):
    assert scheduling.parse_interval(text) == seconds


@pytest.mark.parametrize("text", ["5m", "8d", "6", "6x", "", "-1h"])
def test_parse_interval_rejects(text):
    with pytest.raises(scheduling.ScheduleError):
        scheduling.parse_interval(text)


ENV = {"HEALTH_DB_PATH": "/data/my health.db", "QS_OURA_TOKEN": "never-written", "HEALTH_DB_PASSPHRASE": "nope"}


def test_launchd_plist_generation(tmp_path):
    plan = scheduling.plan("launchd", 21600, home=tmp_path, environ=ENV)
    ((path, content),) = plan.files.items()
    assert path == tmp_path / "Library" / "LaunchAgents" / "com.quantifiedself.sync.plist"
    plist = plistlib.loads(content)
    assert plist["Label"] == "com.quantifiedself.sync"
    assert plist["ProgramArguments"][-1] == "sync" and Path(plist["ProgramArguments"][0]).is_absolute()
    assert plist["StartInterval"] == 21600 and plist["RunAtLoad"] is True
    assert plist["EnvironmentVariables"] == {"HEALTH_DB_PATH": "/data/my health.db"}  # no secret is copied
    assert b"never-written" not in content and b"nope" not in content


def test_systemd_unit_generation(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    plan = scheduling.plan("systemd", 21600, home=tmp_path, environ=ENV)
    unit_dir = tmp_path / ".config" / "systemd" / "user"
    service = plan.files[unit_dir / "quantified-self-sync.service"].decode()
    timer = plan.files[unit_dir / "quantified-self-sync.timer"].decode()
    assert "Type=oneshot" in service and 'Environment="HEALTH_DB_PATH=/data/my health.db"' in service
    assert "ExecStart=" in service and service.rstrip().endswith('"sync"')
    assert "never-written" not in service and "nope" not in service
    assert "OnUnitActiveSec=21600s" in timer and "WantedBy=timers.target" in timer
    assert ["systemctl", "--user", "enable", "--now", "quantified-self-sync.timer"] in plan.activate


def test_systemd_quoting_escapes_specifiers_and_quotes():
    service, _ = scheduling.systemd_units(['/opt/a "b"/100%/$HOME/qs', "sync"], 3600, {})
    assert 'ExecStart="/opt/a \\"b\\"/100%%/$$HOME/qs" "sync"' in service
    with pytest.raises(scheduling.ScheduleError):
        scheduling.systemd_units(["/bin/x\nExecStart=/bin/evil"], 3600, {})


def test_install_and_uninstall_write_files_and_run_the_scheduler(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    ran: list[list[str]] = []

    def runner(cmd):
        ran.append(cmd)
        return 0

    plan = scheduling.plan("systemd", 3600, home=tmp_path, environ={})
    written = scheduling.install(plan, runner=runner)
    assert all(p.exists() and (p.stat().st_mode & 0o777) == 0o644 for p in written)
    assert ran == plan.activate
    removed = scheduling.uninstall(plan, runner=runner)
    assert set(removed) == set(written) and not any(p.exists() for p in written)
    assert ["systemctl", "--user", "disable", "--now", "quantified-self-sync.timer"] in ran


def test_failed_activation_is_an_error(tmp_path):
    plan = scheduling.plan("launchd", 3600, home=tmp_path, environ={})
    # The first launchd command unloads an older copy and may fail; the bootstrap must not.
    with pytest.raises(scheduling.ScheduleError, match="bootstrap"):
        scheduling.install(plan, runner=lambda cmd: 0 if cmd[1] == "bootout" else 5)


# ---- CLI -------------------------------------------------------------------------------------------------------------


def test_cli_sync_with_nothing_connected_exits_1(db_path, capsys):
    assert sync_cli.main(["sync", "--db-path", str(db_path)]) == 1
    assert "no provider is connected" in capsys.readouterr().err


def test_cli_schedule_print_writes_nothing(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert sync_cli.main(["schedule", "install", "--every", "6h", "--platform", "systemd", "--print"]) == 0
    out = capsys.readouterr().out
    assert "OnUnitActiveSec=21600s" in out and not (tmp_path / ".config").exists()


def test_cli_connect_listen_prints_a_new_token_once_to_a_terminal(keychain, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert sync_cli.main(["connect", "listen"]) == 0
    token = keychain.get_password(credentials.SERVICE_NAME, "listen:token")
    assert token and len(token) >= 24 and token in capsys.readouterr().out
    assert sync_cli.main(["connect", "listen"]) == 0
    assert token not in capsys.readouterr().out  # never printed again
    assert keychain.get_password(credentials.SERVICE_NAME, "listen:token") == token

    assert sync_cli.main(["connect", "listen", "--rotate"]) == 0
    rotated = keychain.get_password(credentials.SERVICE_NAME, "listen:token")
    assert rotated != token and rotated in capsys.readouterr().out


def test_cli_connect_listen_refuses_to_print_a_token_into_a_log_or_pipe(keychain, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert sync_cli.main(["connect", "listen"]) == 1
    captured = capsys.readouterr()
    assert "non-interactive" in captured.err and "Bearer" not in captured.out + captured.err
    assert keychain.get_password(credentials.SERVICE_NAME, "listen:token") is None  # nothing generated or stored


def test_cli_has_no_way_to_print_a_stored_token(keychain, capsys):
    keychain.set_password(credentials.SERVICE_NAME, "listen:token", LISTEN_TOKEN)
    with pytest.raises(SystemExit):
        sync_cli.main(["connect", "listen", "--show"])
    assert sync_cli.main(["connect", "listen"]) == 0
    assert LISTEN_TOKEN not in capsys.readouterr().out


def test_cli_listen_creates_the_database_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("QS_LISTEN_TOKEN", LISTEN_TOKEN)
    started = {}

    def fake_serve_forever(self):
        started["db"] = self.db_path
        raise KeyboardInterrupt

    monkeypatch.setattr("connectors.listen.IngestServer.serve_forever", fake_serve_forever)
    db = tmp_path / "new" / "dir" / "health.db"
    assert sync_cli.main(["listen", "--port", "0", "--db-path", str(db)]) == 0
    assert started["db"] == db and db.exists()


def test_cli_status_lists_streams(db_path, conn, capsys):
    record_success(conn, "oura", "sleep", "2026-03-09")
    assert sync_cli.main(["status", "--db-path", str(db_path)]) == 0
    out = capsys.readouterr().out
    assert "oura/sleep: ok" in out and "cursor 2026-03-09" in out


def test_the_mcp_server_does_not_import_the_connectors():
    code = "import sys, server; assert not [m for m in sys.modules if m.split('.')[0] in ('connectors', 'sync_cli')]"
    subprocess.run([sys.executable, "-c", code], cwd=REPO, check=True)
