"""
Local webhook receiver for Apple Health data pushed from the phone (the Health Auto Export app's REST API
automation, or an iOS Shortcut that POSTs the same JSON).

  POST /ingest/apple-health   Authorization: Bearer <token>, Content-Type: application/json, body: a Health Auto
                              Export payload ({"data": {"metrics": [...], "workouts": [...]}}). Loaded through
                              the existing health-auto-export adapter and init_db.import_adapted, exactly as
                              `quantified-self-init-db file.json --source health-auto-export` would, and recorded
                              in sync_state as ('apple-health', 'health-auto-export').
  GET  /health                {"status": "ok"}; no authentication and no data.

Standard library only (http.server). Binds 127.0.0.1:8787 by default. The bearer token comes from
QS_LISTEN_TOKEN or the keychain (created by `quantified-self-sync connect listen`) and is compared in constant
time before the body is read. A request without Content-Length, over the size limit, not JSON, or not a JSON
object is refused before the adapter sees it. Responses carry counts only, never a value from the payload, and
the request log names method, path and status only.

The server speaks plain HTTP. On another interface (--host for a LAN or Tailscale address) the token and the
health data travel unencrypted unless the network itself encrypts them (Tailscale/WireGuard does) or a TLS proxy
sits in front.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from connectors import credentials
from connectors.base import ConnectorError, PayloadError, ingest_payload, mark_running, record_failure, record_success
from logic import connect_writable, ensure_schema

logger = logging.getLogger("quantified-self-sync")

PROVIDER = "apple-health"
STREAM = "health-auto-export"
ADAPTER = "health-auto-export"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024
INGEST_PATH = "/ingest/apple-health"
HEALTH_PATH = "/health"
MIN_TOKEN_LENGTH = 24
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


def generate_listen_token() -> str:
    return secrets.token_urlsafe(32)


def load_listen_token() -> str:
    """The receiver's bearer token from QS_LISTEN_TOKEN or the keychain. Raises ConnectorError if there is none
    or it is too short to be a real secret."""
    token = credentials.get_secret("listen", "token")
    if not token:
        raise ConnectorError(
            "no listener token: run `quantified-self-sync connect listen` (stores one in the keychain) "
            "or set QS_LISTEN_TOKEN"
        )
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConnectorError(f"the listener token must be at least {MIN_TOKEN_LENGTH} characters long")
    return token


def is_loopback(host: str) -> bool:
    return host in _LOOPBACK or host.startswith("127.")


class IngestServer(HTTPServer):
    def __init__(self, address: tuple[str, int], *, db_path: Path, token: str, max_body_bytes: int) -> None:
        if len(token) < MIN_TOKEN_LENGTH:
            raise ValueError(f"the listener token must be at least {MIN_TOKEN_LENGTH} characters long")
        if max_body_bytes < 1:
            raise ValueError("max_body_bytes must be positive")
        self.db_path = Path(db_path)
        self.token = token.encode("utf-8")
        self.max_body_bytes = max_body_bytes
        conn = connect_writable(self.db_path)
        try:
            ensure_schema(conn)
        finally:
            conn.close()
        super().__init__(address, _IngestHandler)


class _IngestHandler(BaseHTTPRequestHandler):
    server: IngestServer
    server_version = "quantified-self-listen"
    sys_version = ""
    timeout = 30  # seconds a client may stall before the connection is dropped

    # ---- helpers -------------------------------------------------------------------------------------------------

    def _send_json(self, status: int, body: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        scheme, _, presented = header.partition(" ")
        if scheme.lower() != "bearer" or not presented.strip():
            return False
        return hmac.compare_digest(presented.strip().encode("utf-8"), self.server.token)

    def _path(self) -> str:
        return urlsplit(self.path).path

    # ---- routes --------------------------------------------------------------------------------------------------

    def do_GET(self) -> None:
        if self._path() == HEALTH_PATH:
            self._send_json(200, {"status": "ok"})
        elif self._path() == INGEST_PATH:
            self._send_json(405, {"error": "method not allowed"}, {"Allow": "POST"})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self._path() != INGEST_PATH:
            self._send_json(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"}, {"WWW-Authenticate": 'Bearer realm="quantified-self"'})
            return
        raw_length = self.headers.get("Content-Length")
        if raw_length is None or not raw_length.strip().isdigit():
            self._send_json(411, {"error": "Content-Length required"})
            return
        length = int(raw_length)
        if length > self.server.max_body_bytes:
            self._send_json(413, {"error": "payload too large", "max_bytes": self.server.max_body_bytes})
            return
        content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            self._send_json(415, {"error": "Content-Type must be application/json"})
            return
        body = self.rfile.read(length)
        if len(body) != length:
            self._send_json(400, {"error": "incomplete body"})
            return
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, {"error": "body is not valid JSON"})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "body must be a JSON object"})
            return
        self._ingest(payload)

    def _ingest(self, payload: dict[str, Any]) -> None:
        try:
            conn = connect_writable(self.server.db_path)
        except Exception as exc:
            logger.error("listener could not open the database (%s)", type(exc).__name__)
            self._send_json(500, {"error": "database unavailable"})
            return
        try:
            mark_running(conn, PROVIDER, STREAM)
            try:
                result = ingest_payload(conn, ADAPTER, "health-auto-export-webhook.json", payload)
            except PayloadError as exc:
                record_failure(conn, PROVIDER, STREAM, str(exc))
                self._send_json(422, {"error": "not a Health Auto Export payload with supported data"})
                return
            except Exception as exc:  # one bad request must not take the server down
                record_failure(conn, PROVIDER, STREAM, f"{type(exc).__name__} while importing")
                logger.error("listener import failed (%s)", type(exc).__name__)
                self._send_json(500, {"error": "import failed"})
                return
            record_success(conn, PROVIDER, STREAM, result.latest_day)
            stats = result.outcome.stats
            self._send_json(
                200,
                {
                    "status": "ok",
                    "records_seen": stats["seen"],
                    "added": stats["added"],
                    "updated": stats["updated"],
                    "unchanged": stats["unchanged"],
                    "skipped": result.outcome.skipped,
                },
            )
        finally:
            conn.close()

    def _method_not_allowed(self) -> None:
        self._send_json(405, {"error": "method not allowed"})

    do_PUT = do_DELETE = do_PATCH = _method_not_allowed

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        # Method, path and status only: http.server would also write the client address and the raw request line.
        path = urlsplit(getattr(self, "path", "") or "").path
        logger.info("%s %s -> %s", getattr(self, "command", None) or "-", path or "-", code)

    def log_message(self, format: str, *args: Any) -> None:
        return  # http.server's error lines quote the raw request line; log_request above covers every response


def make_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    db_path: Path,
    token: str,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
) -> IngestServer:
    return IngestServer((host, port), db_path=db_path, token=token, max_body_bytes=max_body_bytes)
