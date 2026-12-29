"""Bearer-token authentication for the optional HTTP transport (SEC-019). stdio never goes through this.

One shared token, read from HEALTH_HTTP_BEARER_TOKEN, is kept in memory only: it is never stored, logged or echoed.
"""

from __future__ import annotations

import hmac
import logging
import os
import re

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

HTTP_BEARER_TOKEN_ENV = "HEALTH_HTTP_BEARER_TOKEN"
MIN_TOKEN_LENGTH = 32
_TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/-]+=*")  # RFC 6750 b64token

logger = logging.getLogger("quantified-self-mcp")


def bearer_token_from_env() -> str:
    """The configured token. Raises ValueError (which never contains the value) if it is missing or unusable."""
    token = os.environ.get(HTTP_BEARER_TOKEN_ENV, "")
    if not token:
        raise ValueError(f"the HTTP transport requires a bearer token: set {HTTP_BEARER_TOKEN_ENV}")
    if len(token) < MIN_TOKEN_LENGTH or _TOKEN_RE.fullmatch(token) is None:
        raise ValueError(
            f"{HTTP_BEARER_TOKEN_ENV} is invalid: it must be at least {MIN_TOKEN_LENGTH} characters of "
            "A-Z a-z 0-9 . _ ~ + / - (optionally ending in =), with no spaces or newlines"
        )
    return token


class BearerAuthMiddleware:
    """ASGI middleware: nothing but lifespan events reaches the app without `Authorization: Bearer <token>`.

    It covers every path and method, and answers without reading the request body. With no usable token it fails
    closed: ASGI start-up is reported as failed, and any request that still arrives is refused.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._token: bytes | None = None
        self._config_error = ""
        try:
            self._token = bearer_token_from_env().encode("ascii")
        except ValueError as exc:
            self._config_error = str(exc)
            logger.error("HTTP authentication is not configured: %s", exc)

    def _authorized(self, headers: Headers) -> bool:
        values = headers.getlist("authorization")
        if self._token is None or len(values) != 1:
            return False
        scheme, _, credential = values[0].partition(" ")
        if scheme.lower() != "bearer":
            return False
        return hmac.compare_digest(credential.encode("latin-1"), self._token)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            if self._token is None:
                await receive()
                await send({"type": "lifespan.startup.failed", "message": self._config_error})
                return
            await self.app(scope, receive, send)
            return
        if self._authorized(Headers(scope=scope)):
            await self.app(scope, receive, send)
            return
        # A client that wrongly put a credential in the URL must not get it into the server's access log, which
        # reads this same scope. Nothing from the request is logged here.
        scope["query_string"] = b""
        logger.warning("Rejected an unauthenticated HTTP request (401).")
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        response = PlainTextResponse("Unauthorized", status_code=401, headers={"WWW-Authenticate": "Bearer"})
        await response(scope, receive, send)
