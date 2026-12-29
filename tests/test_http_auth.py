"""SEC-019 (bearer authentication on the HTTP transport) and SEC-027 (HTTP only when explicitly selected).

Real subprocesses and real loopback requests; standard library clients only (importing httpx here would break
tests/test_jev_contract.py's "no HTTP library was imported" check). Every token is generated per run.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

import http_auth
import server

REPO = Path(__file__).resolve().parent.parent
TOKEN = secrets.token_urlsafe(32)
PROTOCOL = "2025-03-26"
_SCRUBBED = ("PORT", "FASTMCP_HOST", "FASTMCP_PORT", "FASTMCP_TRANSPORT", "PYTHONPATH", "QS_TOOL_TELEMETRY_PATH")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED and not k.startswith("HEALTH_")}
    env.update(HEALTH_DB_PATH=str(tmp_path / "health.db"), FASTMCP_CHECK_FOR_UPDATES="off", **extra)
    return env


def _rpc(method, params=None, id=1):
    message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if id is not None:
        message["id"] = id
    return json.dumps(message).encode()


INITIALIZE = _rpc(
    "initialize", {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "auth-test", "version": "0"}}
)


def _request(port, method="POST", path="/mcp", body=INITIALIZE, authorization=(), extra=None):
    """`authorization` is a sequence so that zero, one or two Authorization headers can be sent."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.putrequest(method, path, skip_host="Host" in (extra or {}))
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        headers.update(extra or {})
        for name, value in headers.items():
            conn.putheader(name, value)
        for value in authorization:
            conn.putheader("Authorization", value)
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        response = conn.getresponse()
        return response.status, dict((k.lower(), v) for k, v in response.getheaders()), response.read()
    finally:
        conn.close()


@contextlib.contextmanager
def _running(command, env, port, log_path):
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(command, cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 60
            while True:
                assert proc.poll() is None, log_path.read_text(errors="replace")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        break
                except OSError:
                    assert time.monotonic() < deadline, "server never started listening"
                    time.sleep(0.25)
            yield
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def _command(launcher, port):
    return {
        "main": [sys.executable, "server.py", "--transport", "http", "--port", str(port)],
        "asgi": [sys.executable, "-m", "uvicorn", "server:app", "--port", str(port)],
        "fastmcp-run": [
            sys.executable,
            "-c",
            "from fastmcp.cli import app; app()",
            "run",
            "server.py:mcp",
            "--transport",
            "http",
            "--port",
            str(port),
        ],
    }[launcher]


@pytest.fixture(scope="module", params=["main", "asgi", "fastmcp-run"])
def http_server(request, tmp_path_factory):
    """One real server per way this project can be served over HTTP."""
    tmp_path = tmp_path_factory.mktemp("auth")
    port = _free_port()
    log = tmp_path / "server.log"
    telemetry = tmp_path / "telemetry.jsonl"
    env = _env(tmp_path, HEALTH_HTTP_BEARER_TOKEN=TOKEN, QS_TOOL_TELEMETRY_PATH=str(telemetry))
    with _running(_command(request.param, port), env, port, log):
        yield port, log, telemetry


@pytest.mark.parametrize("scheme", ["Bearer", "bearer"])
def test_valid_token_is_accepted(http_server, scheme):
    status, _, body = _request(http_server[0], authorization=[f"{scheme} {TOKEN}"])
    assert status == 200
    assert b"Quantified Self" in body


@pytest.mark.parametrize(
    "authorization",
    [
        [],  # missing
        [f"Bearer {secrets.token_urlsafe(32)}"],  # wrong
        [f"Bearer {TOKEN[:-1]}"],
        [f"Bearer {TOKEN}x"],
        [""],
        ["Bearer"],
        ["Bearer "],  # empty credential
        [TOKEN],  # no scheme
        [f"Basic {TOKEN}"],
        [f"Token {TOKEN}"],
        [f"Bearer  {TOKEN}"],
        [f"Bearer\t{TOKEN}"],
        [f"Bearer {TOKEN} extra"],
        [f"Bearer {TOKEN}, Bearer {TOKEN}"],
        [f"Bearer {TOKEN}", f"Bearer {TOKEN}"],  # duplicate header
        ["Bearer caf\u00e9"],  # non-ASCII must be a 401, not a crash
    ],
)
def test_bad_credentials_get_401_without_details(http_server, authorization):
    status, headers, body = _request(http_server[0], authorization=authorization)
    assert status == 401
    assert headers["www-authenticate"] == "Bearer"
    assert body == b"Unauthorized"


@pytest.mark.parametrize("name", ["token", "access_token", "authorization", "bearer"])
def test_token_in_the_query_string_is_not_accepted(http_server, name):
    port, log, _ = http_server
    status, _, _ = _request(port, path=f"/mcp?{name}={TOKEN}")
    assert status == 401
    assert TOKEN not in log.read_text(errors="replace")  # nor left in the access log


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
@pytest.mark.parametrize("path", ["/mcp", "/mcp/", "/", "/sse", "/messages/", "/health", "/.well-known/x", "/nope"])
def test_every_path_and_method_requires_the_token(http_server, method, path):
    # Includes a CORS preflight (OPTIONS): there is no unauthenticated exception of any kind.
    status, headers, _ = _request(
        http_server[0], method=method, path=path, extra={"Access-Control-Request-Method": "POST"}
    )
    assert status == 401
    assert "access-control-allow-origin" not in headers


def test_unauthenticated_requests_cannot_reach_tools_or_resources(http_server):
    port = http_server[0]
    auth = [f"Bearer {TOKEN}"]
    status, headers, _ = _request(port, authorization=auth)
    assert status == 200
    session = {"mcp-session-id": headers["mcp-session-id"], "mcp-protocol-version": PROTOCOL}
    ready = _rpc("notifications/initialized", id=None)
    assert _request(port, body=ready, authorization=auth, extra=session)[0] == 202

    calls = [
        _rpc("tools/list", id=2),
        _rpc("tools/call", {"name": "read_health_data", "arguments": {}}, id=3),
        _rpc("resources/read", {"uri": "health://metrics/schema"}, id=4),
    ]
    for body in calls:
        # A valid session id is not a credential.
        assert _request(port, body=body, extra=session)[0] == 401
        status, _, answer = _request(port, body=body, authorization=auth, extra=session)
        assert status == 200 and b'"result"' in answer, answer


def test_host_and_origin_are_checked_before_the_token(http_server):
    port = http_server[0]
    for extra in ({"Host": "rebind.attacker.example"}, {"Origin": "http://rebind.attacker.example"}):
        for authorization in ([], [f"Bearer {TOKEN}"]):
            status, _, _ = _request(port, authorization=authorization, extra=extra)
            assert status == 403, (extra, bool(authorization))


def test_token_is_absent_from_responses_logs_and_telemetry(http_server):
    port, log, telemetry = http_server
    auth = [f"Bearer {TOKEN}"]
    _, headers, body = _request(port, authorization=auth)
    session = {"mcp-session-id": headers["mcp-session-id"], "mcp-protocol-version": PROTOCOL}
    _request(port, body=_rpc("notifications/initialized", id=None), authorization=auth, extra=session)
    call = _rpc("tools/call", {"name": "read_health_data", "arguments": {}}, id=2)
    _, _, result = _request(port, body=call, authorization=auth, extra=session)
    _, _, failure = _request(port, authorization=[f"Bearer {TOKEN}x"])
    for text in (body, result, failure):
        assert TOKEN.encode() not in text
    assert "read_health_data" in telemetry.read_text()  # telemetry really was written
    assert TOKEN not in telemetry.read_text()
    assert TOKEN not in log.read_text(errors="replace")


@pytest.mark.parametrize("token", [None, "", "short", " " * 40, "a" * 40 + "\n", "a b" * 20, "\u00e9" * 40])
def test_http_start_up_refuses_a_missing_or_invalid_token(tmp_path, token):
    port = _free_port()
    extra = {} if token is None else {"HEALTH_HTTP_BEARER_TOKEN": token}
    result = subprocess.run(
        _command("main", port), cwd=REPO, env=_env(tmp_path, **extra), capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 2
    assert "HEALTH_HTTP_BEARER_TOKEN" in result.stderr
    if token and token.strip():
        assert token.strip() not in result.stderr


@pytest.mark.parametrize("launcher", ["asgi", "fastmcp-run"])
def test_other_launchers_do_not_serve_without_a_token(tmp_path, launcher):
    port = _free_port()
    result = subprocess.run(
        _command(launcher, port), cwd=REPO, env=_env(tmp_path), capture_output=True, text=True, timeout=60
    )
    assert result.returncode != 0
    assert "HEALTH_HTTP_BEARER_TOKEN" in result.stderr + result.stdout


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"PORT": "{port}"},
        {"FASTMCP_HOST": "0.0.0.0"},
        {"FASTMCP_TRANSPORT": "http", "FASTMCP_PORT": "{port}"},
        {"PORT": "{port}", "FASTMCP_HOST": "0.0.0.0", "HEALTH_HTTP_BEARER_TOKEN": TOKEN},
    ],
)
def test_no_environment_variable_activates_http(tmp_path, extra):
    port = _free_port()
    env = _env(tmp_path, **{k: v.format(port=port) for k, v in extra.items()})
    # A real stdio exchange: the server answers initialize on stdout.
    proc = subprocess.Popen(
        [sys.executable, "server.py"],
        cwd=REPO,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        proc.stdin.write(INITIALIZE + b"\n")
        proc.stdin.flush()
        assert b"Quantified Self" in proc.stdout.readline()
        with pytest.raises(OSError), socket.create_connection(("127.0.0.1", port), timeout=1):
            pass
    finally:
        proc.kill()
        proc.wait(timeout=10)


@pytest.mark.parametrize("argv", [["--port", "8000"], ["-p", "8000"], ["--host", "0.0.0.0"]])
def test_http_options_without_http_transport_are_an_error(argv, capsys):
    with pytest.raises(SystemExit) as excinfo:
        server.main(argv)
    assert excinfo.value.code == 2
    assert "--transport http" in capsys.readouterr().err


@pytest.mark.parametrize("port", ["abc", "0", "70000", ""])
def test_invalid_port_is_refused(monkeypatch, capsys, port):
    monkeypatch.setenv("PORT", port)
    with pytest.raises(SystemExit) as excinfo:
        server.main(["--transport", "http"])
    assert excinfo.value.code == 2
    assert "port" in capsys.readouterr().err


def test_comparison_is_constant_time(monkeypatch):
    seen = []
    monkeypatch.setenv(http_auth.HTTP_BEARER_TOKEN_ENV, TOKEN)
    monkeypatch.setattr(http_auth.hmac, "compare_digest", lambda a, b: seen.append((a, b)) or False)
    middleware = http_auth.BearerAuthMiddleware(app=None)
    assert middleware._authorized(http_auth.Headers({"authorization": "Bearer nope"})) is False
    assert seen == [(b"nope", TOKEN.encode())]
