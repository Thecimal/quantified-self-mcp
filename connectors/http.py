"""
A minimal HTTPS client for the sync connectors, on the standard library only (no new dependency).

A Transport is any callable (method, url, headers, body) -> HttpResponse, so connectors take one as a
constructor argument and tests pass a fake: the test suite never reaches a real provider. The default,
urllib_transport, refuses plain-HTTP URLs and does not follow redirects, so a bearer token is never re-sent to
a URL the connector did not choose, and caps how much of a response it reads.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlsplit

DEFAULT_TIMEOUT_S = 30
MAX_RESPONSE_BYTES = 32 * 1024 * 1024


class TransportError(RuntimeError):
    """No usable HTTP response: a network failure, a timeout, a refused URL or an oversized body. The message
    names the host and the error class only, never a header or a token."""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)  # names lower-cased

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


class Transport(Protocol):
    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None = None) -> HttpResponse: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError for the 3xx, which is returned as a plain response


def urllib_transport(method: str, url: str, headers: dict[str, str], body: bytes | None = None) -> HttpResponse:
    host = urlsplit(url).hostname or "?"
    if urlsplit(url).scheme != "https":
        raise TransportError(f"refusing a non-HTTPS URL for {host}")
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with opener.open(request, timeout=DEFAULT_TIMEOUT_S) as response:
            data = response.read(MAX_RESPONSE_BYTES + 1)
            status, raw_headers = response.status, response.headers
    except urllib.error.HTTPError as exc:
        data = exc.read(MAX_RESPONSE_BYTES + 1) if exc.fp is not None else b""
        status, raw_headers = exc.code, exc.headers
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TransportError(f"could not reach {host} ({type(exc).__name__})") from None
    if len(data) > MAX_RESPONSE_BYTES:
        raise TransportError(f"response from {host} is larger than {MAX_RESPONSE_BYTES} bytes")
    return HttpResponse(status, data, {k.lower(): v for k, v in (raw_headers or {}).items()})
