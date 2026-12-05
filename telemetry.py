"""
Tool-invocation telemetry
==========================

One central, privacy-safe record of every MCP tool call. It is taken by a FastMCP middleware
(ToolTelemetryMiddleware, registered in server.py), the single place every call passes through, so no tool
implementation had to change and a newly registered tool is observed without any extra code.

What is recorded is an explicit allowlist, field by field (ToolInvocation): the tool's name, whether the call
succeeded, how long it took, a sanitized error *category*, when it happened, the MCP request id, and, when an
evaluator set them, a correlation label and the evaluator version. Nothing else is read: not the arguments, not the
result, not the prompt, not an error's message (an error message echoes whatever the caller typed, such as a
rejected date or a metric value). Every field is re-validated when it is recorded, so a bug in the caller cannot put
free text into the record.

Recording can never break a tool: the middleware re-raises the tool's own exception untouched, and a failure in the
recorder or its sink is swallowed (one warning, no message text). Records are kept in memory (the last
DEFAULT_MAX_EVENTS) and are written to a file only when QS_TOOL_TELEMETRY_PATH names one (JSON lines, owner-only
permissions). It is a local file, never a network service, and it is off unless asked for.

Only calls that arrive through the MCP request path are observed. A tool function called directly from Python is
not, and neither is anything that happens inside a tool beyond its total duration.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext

import errors

# The server's own logger name, as privacy.py does, so a telemetry warning appears under the same identity.
logger = logging.getLogger("quantified-self-mcp")

TELEMETRY_PATH_ENV = "QS_TOOL_TELEMETRY_PATH"
DEFAULT_MAX_EVENTS = 1000
UNREGISTERED_TOOL = "(unregistered)"

# The closed set `error_category` can take. A ToolError contributes only its stable "[code]" prefix (errors.py),
# and only when that code is one the server defines; everything else is one of the generic categories below.
KNOWN_ERROR_CODES = frozenset(
    value for name, value in vars(errors).items() if name.startswith("ERR_") and isinstance(value, str)
)
CATEGORY_TOOL_ERROR = "tool_error"
CATEGORY_INVALID_ARGUMENTS = "invalid_arguments"
CATEGORY_UNKNOWN_TOOL = "unknown_tool"
CATEGORY_CANCELLED = "cancelled"
CATEGORY_INTERNAL = "internal_error"
ERROR_CATEGORIES = KNOWN_ERROR_CODES | {
    CATEGORY_TOOL_ERROR,
    CATEGORY_INVALID_ARGUMENTS,
    CATEGORY_UNKNOWN_TOOL,
    CATEGORY_CANCELLED,
    CATEGORY_INTERNAL,
}

_TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_LABEL = re.compile(r"[A-Za-z0-9_.:\-]{1,64}")
_ERROR_CODE_PREFIX = re.compile(r"\[([a-z_]{1,40})\]")


def safe_label(value: Any) -> str | None:
    """`value` as a short identifier (letters, digits and _ . : -), or None: free text is never accepted."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)
    return text if _LABEL.fullmatch(text) else None


def safe_tool_name(value: Any) -> str:
    """The tool's name when it has the shape of a registered tool's name, else a fixed placeholder."""
    return value if isinstance(value, str) and _TOOL_NAME.fullmatch(value) else UNREGISTERED_TOOL


def error_category(exc: BaseException) -> str:
    """The category of a failed call, from a closed set. Never any part of the exception's message."""
    if isinstance(exc, asyncio.CancelledError) or not isinstance(exc, Exception):
        return CATEGORY_CANCELLED
    name = type(exc).__name__
    if name == "NotFoundError":
        return CATEGORY_UNKNOWN_TOOL
    if name == "ValidationError":
        return CATEGORY_INVALID_ARGUMENTS
    if isinstance(exc, ToolError):
        match = _ERROR_CODE_PREFIX.match(str(exc))
        return match.group(1) if match and match.group(1) in KNOWN_ERROR_CODES else CATEGORY_TOOL_ERROR
    return CATEGORY_INTERNAL


@dataclass(frozen=True)
class ToolInvocation:
    """One observed tool call. These fields are the whole record: there is nowhere to put anything else."""

    seq: int  # order of observation within this recorder
    timestamp: str  # when the call finished, UTC, millisecond precision
    tool: str  # the tool's name, or UNREGISTERED_TOOL
    success: bool
    duration_ms: float
    error_category: str | None  # a member of ERROR_CATEGORIES when the call failed, else None
    request_id: str | None  # the MCP request id, when the transport supplies one
    correlation_id: str | None  # a label an evaluator set to group the calls of one run
    evaluator_version: str | None  # the evaluator's version, when an evaluator is driving the server

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "timestamp": self.timestamp,
            "tool": self.tool,
            "success": self.success,
            "duration_ms": self.duration_ms,
            "error_category": self.error_category,
            "request_id": self.request_id,
            "correlation_id": self.correlation_id,
            "evaluator_version": self.evaluator_version,
        }


class ToolTelemetry:
    """A bounded in-memory log of tool invocations, with an optional JSON-lines file as well."""

    def __init__(
        self,
        *,
        max_events: int = DEFAULT_MAX_EVENTS,
        sink_path: str | Path | None = None,
        correlation_id: str | None = None,
        evaluator_version: str | None = None,
    ) -> None:
        self._events: deque[ToolInvocation] = deque(maxlen=max_events)
        self._sink_path = Path(sink_path) if sink_path else None
        self._lock = threading.Lock()
        self._seq = 0
        self._warned = False
        self.correlation_id = safe_label(correlation_id)
        self.evaluator_version = safe_label(evaluator_version)

    @classmethod
    def from_env(cls) -> ToolTelemetry:
        return cls(sink_path=os.environ.get(TELEMETRY_PATH_ENV) or None)

    def set_context(self, *, correlation_id: str | None = None, evaluator_version: str | None = None) -> None:
        """Label the calls recorded from now on (an evaluator does this once per scenario)."""
        self.correlation_id = safe_label(correlation_id)
        self.evaluator_version = safe_label(evaluator_version)

    def record(
        self,
        *,
        tool: Any,
        success: bool,
        duration_seconds: float,
        error_category: str | None = None,
        request_id: Any = None,
    ) -> ToolInvocation | None:
        """Record one call. Never raises: a telemetry failure must not become a tool failure."""
        try:
            category = None
            if not success:
                category = error_category if error_category in ERROR_CATEGORIES else CATEGORY_INTERNAL
            with self._lock:
                self._seq += 1
                invocation = ToolInvocation(
                    seq=self._seq,
                    timestamp=datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                    tool=safe_tool_name(tool),
                    success=bool(success),
                    duration_ms=round(max(float(duration_seconds), 0.0) * 1000, 3),
                    error_category=category,
                    request_id=safe_label(request_id),
                    correlation_id=self.correlation_id,
                    evaluator_version=self.evaluator_version,
                )
                self._events.append(invocation)
                self._write(invocation)
            return invocation
        except Exception as exc:
            self._warn(exc)
            return None

    def snapshot(self) -> list[ToolInvocation]:
        with self._lock:
            return list(self._events)

    def clear(self) -> None:
        with self._lock:
            self._events.clear()

    def _write(self, invocation: ToolInvocation) -> None:
        if self._sink_path is None:
            return
        try:
            line = json.dumps(invocation.to_dict(), sort_keys=True, separators=(",", ":")) + "\n"
            fd = os.open(self._sink_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as sink:
                sink.write(line)
        except Exception as exc:  # the in-memory record is already kept; a bad path must not matter to the call
            self._warn(exc)

    def _warn(self, exc: Exception) -> None:
        if not self._warned:
            self._warned = True
            logger.warning(
                "Tool telemetry could not record a call (%s); tool calls are unaffected.", type(exc).__name__
            )


class ToolTelemetryMiddleware(Middleware):
    """Observes every tools/call at the FastMCP middleware layer, without touching any tool implementation."""

    def __init__(self, telemetry: ToolTelemetry, clock: Callable[[], float] = time.perf_counter) -> None:
        self._telemetry = telemetry
        self._clock = clock

    async def on_call_tool(
        self, context: MiddlewareContext[Any], call_next: Callable[[MiddlewareContext[Any]], Awaitable[Any]]
    ) -> Any:
        started = self._start()
        try:
            result = await call_next(context)
        except BaseException as exc:
            self._observe(context, started, exc)
            raise  # the tool's own failure, exactly as it was
        self._observe(context, started, None)
        return result

    def _start(self) -> float | None:
        try:
            return self._clock()
        except Exception as exc:
            self._telemetry._warn(exc)
            return None

    def _observe(self, context: MiddlewareContext[Any], started: float | None, exc: BaseException | None) -> None:
        try:
            elapsed = 0.0 if started is None else self._clock() - started
            category = None if exc is None else error_category(exc)
            # An unknown name is whatever the caller typed, so it is not recorded; a known tool's name is.
            tool = None if category == CATEGORY_UNKNOWN_TOOL else getattr(context.message, "name", None)
            self._telemetry.record(
                tool=tool,
                success=exc is None,
                duration_seconds=elapsed,
                error_category=category,
                request_id=self._request_id(context),
            )
        except Exception as failure:  # the call is not affected
            self._telemetry._warn(failure)

    @staticmethod
    def _request_id(context: MiddlewareContext[Any]) -> Any:
        try:
            return getattr(context.fastmcp_context, "request_id", None)
        except Exception:  # a context that cannot answer costs only the id, not the rest of the record
            return None
