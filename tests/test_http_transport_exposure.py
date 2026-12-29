"""The HTTP transport (selected with --transport http) must not listen on every
network interface unless the operator explicitly asks for that with FASTMCP_HOST.

Before the fix server.main() hard-coded host="0.0.0.0": anyone who could reach the machine could call every
tool (read, write, clear, export) with no credentials.

It must also refuse requests whose Host or Origin header is not trusted (server.HttpHostOriginGuard). Without
that, a web page could use DNS rebinding to make the owner's browser call the loopback server under the
attacker's hostname and read the responses.
"""

from __future__ import annotations

import asyncio
import http.client
import logging
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from starlette.middleware import Middleware

import server

REPO = Path(__file__).resolve().parent.parent
TOKEN = secrets.token_urlsafe(32)  # fresh per run; never a fixed value
AUTH = {"Authorization": f"Bearer {TOKEN}"}
HTTP_ARGS = ["--transport", "http"]


@pytest.fixture(autouse=True)
def _http_token(monkeypatch):
    monkeypatch.setenv(server.HTTP_BEARER_TOKEN_ENV, TOKEN)


class _RecordingMcp:
    def __init__(self):
        self.calls = []

    def run(self, *args, **kwargs):
        self.calls.append((args, kwargs))


@pytest.fixture
def recorder(monkeypatch):
    rec = _RecordingMcp()
    monkeypatch.setattr(server, "mcp", rec)
    return rec


def test_without_port_the_server_runs_over_stdio(recorder, monkeypatch):
    monkeypatch.delenv("PORT", raising=False)
    server.main()
    assert recorder.calls == [((), {"transport": "stdio"})]


def test_http_transport_never_hard_codes_a_public_bind(recorder, monkeypatch):
    monkeypatch.setenv("PORT", "8123")
    server.main(HTTP_ARGS)
    ((_, kwargs),) = recorder.calls
    assert kwargs["transport"] == "http"
    assert kwargs["port"] == 8123
    # host is left to FastMCP's own setting (127.0.0.1 unless FASTMCP_HOST is set).
    assert kwargs.get("host") in (None, "127.0.0.1", "localhost", "::1")


def test_loopback_http_does_not_warn(recorder, monkeypatch, caplog):
    monkeypatch.setenv("PORT", "8123")
    monkeypatch.setattr(server.fastmcp_settings, "host", "127.0.0.1")
    with caplog.at_level(logging.WARNING, logger="quantified-self-mcp"):
        server.main(HTTP_ARGS)
    assert not [r for r in caplog.records if "without TLS" in r.getMessage()]


def test_explicit_public_host_is_allowed_but_warns(recorder, monkeypatch, caplog):
    monkeypatch.setenv("PORT", "8123")
    monkeypatch.setattr(server.fastmcp_settings, "host", "0.0.0.0")
    with caplog.at_level(logging.WARNING, logger="quantified-self-mcp"):
        server.main(HTTP_ARGS)
    warnings = [r.getMessage() for r in caplog.records if "without TLS" in r.getMessage()]
    assert len(warnings) == 1
    assert "0.0.0.0" in warnings[0] and "FASTMCP_HOST" in warnings[0]
    assert len(recorder.calls) == 1  # still starts: the operator asked for it


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _non_loopback_address() -> str | None:
    # A UDP connect() sends no packet; it only asks the OS which local address would be used.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            addr = s.getsockname()[0]
    except OSError:
        return None
    return None if addr.startswith("127.") else addr


def test_real_server_with_port_is_reachable_on_loopback_only(tmp_path):
    other = _non_loopback_address()
    if other is None:
        pytest.skip("no non-loopback IPv4 address available to probe")
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if k not in {"FASTMCP_HOST", "PYTHONPATH"}}
    env.update(PORT=str(port), HEALTH_DB_PATH=str(tmp_path / "health.db"), FASTMCP_CHECK_FOR_UPDATES="off")
    proc = subprocess.Popen(
        [sys.executable, str(REPO / "server.py"), *HTTP_ARGS],
        cwd=REPO,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while True:
            assert proc.poll() is None, "server exited before listening"
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                assert time.monotonic() < deadline, "server never started listening on loopback"
                time.sleep(0.25)

        # Plain urllib, not fastmcp's HTTP client: importing httpx into the test process would break
        # tests/test_jev_contract.py's "no HTTP library was imported" check.
        initialize = (
            b'{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", '
            b'"capabilities": {}, "clientInfo": {"name": "exposure-test", "version": "0"}}}'
        )
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/mcp",
            data=initialize,
            headers={**AUTH, "Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            assert response.status == 200
            assert b"Quantified Self" in response.read()

        with pytest.raises(OSError), socket.create_connection((other, port), timeout=2):
            pass
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


# ---- Host / Origin validation (DNS-rebinding protection) -------------------------------------------------------------
#
# The in-process tests drive the real Starlette app FastMCP builds, with the guard installed exactly as server.py
# installs it, through raw ASGI calls (no httpx: see the note above). PROBE_PATH is not a route, so 404 means the
# guard let the request through and 403 means it refused it.

PROBE_PATH = "/__host_origin_probe__"


def _asgi_send(app, headers, scope_type="http"):
    scope = {
        "type": scope_type,
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "scheme": "http" if scope_type == "http" else "ws",
        "path": PROBE_PATH,
        "raw_path": PROBE_PATH.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in headers],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }
    if scope_type == "http":
        scope["method"] = "GET"
    sent = []

    async def receive():
        if scope_type == "http":
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "websocket.connect"}

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent


def _status(app, host="127.0.0.1:8000", origin=None, extra_headers=()):
    headers = [("authorization", AUTH["Authorization"])]
    if host is not None:
        headers.append(("host", host))
    if origin is not None:
        headers.append(("origin", origin))
    headers.extend(extra_headers)
    return next(m["status"] for m in _asgi_send(app, headers) if m["type"] == "http.response.start")


@pytest.fixture
def guarded_app(monkeypatch):
    """A fresh HTTP app with the guard, configured from the given env values (None = unset)."""

    def _make(hosts=None, origins=None):
        for name, value in ((server.HTTP_ALLOWED_HOSTS_ENV, hosts), (server.HTTP_ALLOWED_ORIGINS_ENV, origins)):
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        return server.mcp.http_app(middleware=[Middleware(server.HttpHostOriginGuard)])

    return _make


@pytest.mark.parametrize(
    "host",
    [
        "localhost:8000",
        "localhost",
        "LOCALHOST:8000",
        "127.0.0.1:8000",
        "127.0.0.1",
        "[::1]:8000",
        "[::1]",
        "[0:0:0:0:0:0:0:1]:8000",
    ],
)
def test_loopback_host_is_accepted_by_default(guarded_app, host):
    assert _status(guarded_app(), host=host) == 404


@pytest.mark.parametrize(
    "host",
    [
        "rebind.attacker.example:8000",  # DNS rebinding: the attacker's name, resolved to 127.0.0.1
        "rebind.attacker.example",
        "localhost.attacker.example:8000",  # prefix spoofing
        "127.0.0.1.nip.io:8000",
        "attacker.example@localhost:8000",  # userinfo trick: urlsplit alone would read this as localhost
        "localhost:8000/evil",
        "localhost.:8000",  # trailing dot is a different name; not normalized into an allowed one
        "127.0.0.2:8000",  # loopback, but not one of the allowed addresses
        "2130706433:8000",  # 127.0.0.1 as a decimal integer
        "::1",  # unbracketed IPv6 is malformed in a Host header
        "localhost:notaport",
        "localhost:99999",
        "",
    ],
)
def test_unexpected_host_is_rejected_with_403(guarded_app, host):
    assert _status(guarded_app(), host=host) == 403


def test_missing_or_duplicate_host_is_rejected(guarded_app):
    app = guarded_app()
    assert _status(app, host=None) == 403
    assert _status(app, host="localhost:8000", extra_headers=[("host", "rebind.attacker.example")]) == 403


def test_missing_origin_is_allowed_for_non_browser_clients(guarded_app):
    assert _status(guarded_app(), origin=None) == 404


@pytest.mark.parametrize(
    "origin",
    [
        "http://rebind.attacker.example:8000",  # what a rebinding page sends
        "https://attacker.example",
        "http://localhost:8000",  # no origin is trusted by default, not even loopback ones
        "http://127.0.0.1:3000",  # another local web server's page
        "null",
        "",
    ],
)
def test_any_origin_is_rejected_by_default(guarded_app, origin):
    assert _status(guarded_app(), origin=origin) == 403


def test_explicit_trusted_host_configuration(guarded_app):
    app = guarded_app(hosts=" mcp.example.test , 10.0.0.5,[fd00::1]")
    for host in ("mcp.example.test", "mcp.example.test:443", "MCP.Example.Test:8000", "10.0.0.5:8000", "[fd00::1]:80"):
        assert _status(app, host=host) == 404, host
    assert _status(app, host="localhost:8000") == 404  # loopback names stay allowed
    for host in (
        "attacker.mcp.example.test",  # suffix spoofing: a subdomain of the trusted name
        "evilmcp.example.test",  # suffix spoofing without a dot
        "mcp.example.test.attacker.example",  # the trusted name as a prefix
        "example.test",  # a parent domain
        "10.0.0.50:8000",
    ):
        assert _status(app, host=host) == 403, host


def test_explicit_trusted_origin_configuration(guarded_app):
    app = guarded_app(origins="http://localhost:6274, https://app.example.test")
    for origin in (
        "http://localhost:6274",
        "HTTP://LOCALHOST:6274",
        "https://app.example.test",
        "https://app.example.test:443",
    ):
        assert _status(app, origin=origin) == 404, origin
    for origin in (
        "http://localhost:6275",  # port mismatch
        "http://localhost",  # port mismatch (80)
        "https://localhost:6274",  # scheme mismatch
        "http://127.0.0.1:6274",  # hostname mismatch, even though it is the same machine
        "http://localhost:6274.attacker.example",
        "http://app.example.test",  # scheme and port mismatch
        "https://app.example.test.attacker.example",  # suffix/prefix spoofing
        "https://attacker-app.example.test",
        "http://localhost:6274/path",
    ):
        assert _status(app, origin=origin) == 403, origin
    duplicate = [("origin", "http://rebind.attacker.example")]
    assert _status(app, origin="http://localhost:6274", extra_headers=duplicate) == 403
    # A trusted Origin does not excuse an untrusted Host.
    assert _status(app, host="rebind.attacker.example", origin="http://localhost:6274") == 403


@pytest.mark.parametrize(
    "hosts, origins",
    [
        ("*", None),
        ("*.example.test", None),
        ("mcp.example.test:8000", None),
        ("http://mcp.example.test", None),
        ("mcp.example.test/", None),
        (None, "*"),
        (None, "http://*.example.test"),
        (None, "localhost:6274"),
        (None, "http://localhost:6274/"),
        (None, "ftp://localhost:6274"),
        (None, "http://user@localhost:6274"),
        (None, "null"),
    ],
)
def test_invalid_allowlist_entries_are_refused_not_dropped(guarded_app, hosts, origins):
    app = guarded_app(hosts=hosts, origins=origins)
    with pytest.raises(ValueError, match="HEALTH_HTTP_ALLOWED_"):
        server.http_allowlists_from_env()
    # The ASGI app (as run by `uvicorn server:app`) fails when its middleware is built, before serving anything.
    with pytest.raises(ValueError, match="HEALTH_HTTP_ALLOWED_"):
        _status(app)


def test_fly_app_hostname_is_trusted_exactly(guarded_app, monkeypatch):
    # Manufact deploys server:app on Fly.io behind its proxy, so requests carry <FLY_APP_NAME>.fly.dev as Host.
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    assert _status(guarded_app(), host="mcp-abc-195.fly.dev") == 403
    monkeypatch.setenv("FLY_APP_NAME", "mcp-abc-195")
    app = guarded_app()
    assert _status(app, host="mcp-abc-195.fly.dev") == 404
    assert _status(app, host="MCP-ABC-195.fly.dev:443") == 404
    for host in ("other.fly.dev", "mcp-abc-195.fly.dev.attacker.example", "x.mcp-abc-195.fly.dev", "fly.dev"):
        assert _status(app, host=host) == 403, host


def test_an_unusable_fly_app_name_adds_nothing(guarded_app, monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "bad name/with*chars")
    hosts, _ = server.http_allowlists_from_env()
    assert hosts == {"localhost", "127.0.0.1", "::1"}


def test_rejected_websocket_is_closed_before_accept(guarded_app):
    sent = _asgi_send(guarded_app(), [("host", "rebind.attacker.example")], scope_type="websocket")
    assert sent == [{"type": "websocket.close", "code": 1008}]


def test_rejection_log_names_the_header_but_not_the_request_body(guarded_app, caplog):
    with caplog.at_level(logging.WARNING, logger="quantified-self-mcp"):
        assert _status(guarded_app(), host="rebind.attacker.example:8000") == 403
    (record,) = [r for r in caplog.records if "untrusted" in r.getMessage()]
    assert "Host" in record.getMessage() and "rebind.attacker.example:8000" in record.getMessage()


def test_module_level_asgi_app_is_guarded():
    assert any(m.cls is server.HttpHostOriginGuard for m in server.app.user_middleware)
    assert _status(server.app, host="rebind.attacker.example:8000") == 403


def test_main_installs_the_guard_on_the_http_transport(recorder, monkeypatch):
    monkeypatch.setenv("PORT", "8123")
    monkeypatch.setenv(server.HTTP_ALLOWED_HOSTS_ENV, "mcp.example.test")
    monkeypatch.delenv(server.HTTP_ALLOWED_ORIGINS_ENV, raising=False)
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    server.main(HTTP_ARGS)
    ((_, kwargs),) = recorder.calls
    (middleware,) = kwargs["middleware"]
    assert middleware.cls is server.HttpHostOriginGuard
    # FastMCP's own guard (on by default for loopback since 4.2.10) would run first with none of our allowlists.
    assert kwargs["host_origin_protection"] is False
    hosts, origins = middleware.kwargs["allowlists"]
    assert hosts == {"localhost", "127.0.0.1", "::1", "mcp.example.test"}
    assert origins == frozenset()


def test_main_refuses_to_start_http_with_an_invalid_allowlist(recorder, monkeypatch, capsys):
    monkeypatch.setenv("PORT", "8123")
    monkeypatch.setenv(server.HTTP_ALLOWED_ORIGINS_ENV, "*")
    with pytest.raises(SystemExit) as excinfo:
        server.main(HTTP_ARGS)
    assert excinfo.value.code == 2
    assert recorder.calls == []
    assert server.HTTP_ALLOWED_ORIGINS_ENV in capsys.readouterr().err


def test_stdio_is_unaffected_by_the_http_allowlists(recorder, monkeypatch):
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.setenv(server.HTTP_ALLOWED_HOSTS_ENV, "*")  # invalid, but only HTTP reads it
    monkeypatch.setenv(server.HTTP_ALLOWED_ORIGINS_ENV, "*")
    server.main()
    assert recorder.calls == [((), {"transport": "stdio"})]


INITIALIZE = (
    b'{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", '
    b'"capabilities": {}, "clientInfo": {"name": "exposure-test", "version": "0"}}}'
)


def _server_env(tmp_path, port, **extra):
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"FASTMCP_HOST", "PYTHONPATH", server.HTTP_ALLOWED_HOSTS_ENV, server.HTTP_ALLOWED_ORIGINS_ENV}
    }
    env.update(PORT=str(port), HEALTH_DB_PATH=str(tmp_path / "health.db"), FASTMCP_CHECK_FOR_UPDATES="off", **extra)
    return env


def _post_initialize(port, host, origin=None):
    # http.client sends the Host header given here instead of its own, which urllib can't be relied on to do.
    headers = {**AUTH, "Host": host, "Content-Type": "application/json"}
    headers["Accept"] = "application/json, text/event-stream"
    if origin is not None:
        headers["Origin"] = origin
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("POST", "/mcp", body=INITIALIZE, headers=headers)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def test_real_http_server_enforces_host_and_origin(tmp_path):
    port = _free_port()
    env = _server_env(
        tmp_path,
        port,
        HEALTH_HTTP_ALLOWED_HOSTS="mcp.example.test",
        HEALTH_HTTP_ALLOWED_ORIGINS="http://localhost:6274",
    )
    proc = subprocess.Popen(
        [sys.executable, str(REPO / "server.py"), *HTTP_ARGS],
        cwd=REPO,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while True:
            assert proc.poll() is None, "server exited before listening"
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                assert time.monotonic() < deadline, "server never started listening on loopback"
                time.sleep(0.25)

        accepted = [
            (f"127.0.0.1:{port}", None),
            (f"localhost:{port}", None),
            (f"[::1]:{port}", None),
            ("mcp.example.test", None),  # explicit trusted host
            (f"localhost:{port}", "http://localhost:6274"),  # explicit trusted origin
        ]
        for host, origin in accepted:
            status, body = _post_initialize(port, host, origin)
            assert status == 200, (host, origin, status, body)
            assert b"Quantified Self" in body, (host, origin)

        rejected = [
            (f"rebind.attacker.example:{port}", None),  # DNS rebinding
            ("attacker.mcp.example.test", None),  # suffix spoofing
            ("mcp.example.test.attacker.example", None),
            (f"localhost:{port}", f"http://rebind.attacker.example:{port}"),  # malicious origin
            (f"localhost:{port}", "http://localhost:6275"),  # origin port mismatch
            (f"localhost:{port}", "https://localhost:6274"),  # origin scheme mismatch
            (f"rebind.attacker.example:{port}", "http://localhost:6274"),
        ]
        for host, origin in rejected:
            status, body = _post_initialize(port, host, origin)
            assert status == 403, (host, origin, status, body)
            assert body.startswith(b"Forbidden: untrusted"), (host, origin, body)
            assert b"Quantified Self" not in body
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_real_http_server_does_not_start_with_an_invalid_allowlist(tmp_path):
    port = _free_port()
    result = subprocess.run(
        [sys.executable, str(REPO / "server.py"), *HTTP_ARGS],
        cwd=REPO,
        env=_server_env(tmp_path, port, HEALTH_HTTP_ALLOWED_HOSTS="*.example.test"),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 2
    assert "HEALTH_HTTP_ALLOWED_HOSTS" in result.stderr
    with pytest.raises(OSError), socket.create_connection(("127.0.0.1", port), timeout=1):
        pass
