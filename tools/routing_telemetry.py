"""Routing telemetry: make tool-routing misses visible after the fact.

TOOL_ROUTING_INSTRUCTIONS (server.py) is sent once, at `initialize`. Nothing enforces it, so when a
small model ignores it and grabs `read_health_data` first, the only cost is an extra call that
nobody sees unless they read the client's trace. This middleware records the *sequence* of tool
calls so that cost shows up in the server's own log.

What it can and cannot know
---------------------------
The server sees which tools were called and in what order, never the user's question. So these
flags are signals to tune guard wording against, not verdicts:

  first_call_broad     the first tool call of an episode was a broad read (`read_health_data`).
  broad_then_narrow    a broad read was followed within WINDOW_SECONDS by a narrower retrieval
                       tool. A deliberate drill-down looks identical, so judge by rate, not by
                       any single line.

Episodes, not sessions
----------------------
On the 2026-07-28 MCP protocol every request is its own connection with a fresh session id, so the
server cannot group calls by session. Calls are grouped by idle gap instead: a call that arrives
more than EPISODE_IDLE_SECONDS after the previous one starts a new episode. That fits this server's
normal use (local, one user). With several clients talking to one HTTP server at once their calls
interleave, and the flags get noisier.

Privacy
-------
Arguments and results are never logged: no dates, metric names, values or error text. A line holds
the tool name, an episode number, the position in the episode, the gap since the previous call,
duration, success, and flags.

Output
------
Always: one INFO line per call on the server's logger (stderr; stdout belongs to the stdio
protocol). Opt in to a durable record with QS_ROUTING_LOG=/path/to/routing.jsonl (created 0600),
then summarize it with `python -m tools.routing_telemetry /path/to/routing.jsonl`.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from fastmcp.server.middleware import Middleware

BROAD_TOOLS = frozenset({"read_health_data"})
NARROWER_RETRIEVAL_TOOLS = frozenset({"get_metric_history", "read_measurements", "read_workout_sessions"})
WINDOW_SECONDS = 60.0
EPISODE_IDLE_SECONDS = 300.0
LOG_ENV = "QS_ROUTING_LOG"


class RoutingTelemetryMiddleware(Middleware):
    def __init__(self, logger: logging.Logger, jsonl_path: str | os.PathLike[str] | None = None) -> None:
        self._logger = logger
        path = jsonl_path if jsonl_path is not None else os.environ.get(LOG_ENV)
        self._jsonl_path = Path(path).expanduser() if path else None
        self._episode = 0
        self._index = 0  # calls so far in the current episode
        self._prev_tool: str | None = None
        self._prev_time = 0.0

    def _advance(self, tool: str, now: float) -> tuple[int, int, float | None, list[str]]:
        gap = None if self._prev_tool is None else now - self._prev_time
        if gap is None or gap > EPISODE_IDLE_SECONDS:
            self._episode += 1
            self._index = 0
        flags: list[str] = []
        if self._index == 0 and tool in BROAD_TOOLS:
            flags.append("first_call_broad")
        if (
            self._index > 0
            and self._prev_tool in BROAD_TOOLS
            and tool in NARROWER_RETRIEVAL_TOOLS
            and gap is not None
            and gap <= WINDOW_SECONDS
        ):
            flags.append("broad_then_narrow")
        episode, index = self._episode, self._index
        self._index += 1
        self._prev_tool, self._prev_time = tool, now
        return episode, index, gap, flags

    def _record(self, entry: dict[str, Any]) -> None:
        flags = ",".join(entry["flags"]) or "-"
        self._logger.info(
            "tool_call tool=%s episode=%d idx=%d gap_s=%s ms=%d ok=%s flags=%s",
            entry["tool"],
            entry["episode"],
            entry["idx"],
            "-" if entry["gap_s"] is None else f"{entry['gap_s']:.1f}",
            entry["ms"],
            entry["ok"],
            flags,
        )
        if self._jsonl_path is None:
            return
        fd = os.open(self._jsonl_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")

    async def on_call_tool(self, context, call_next):  # type: ignore[no-untyped-def]
        tool = str(getattr(context.message, "name", "unknown"))
        started = time.monotonic()
        try:
            episode, index, gap, flags = self._advance(tool, started)
        except Exception:  # telemetry must never break a tool call
            return await call_next(context)
        ok = True
        try:
            return await call_next(context)
        except BaseException:
            ok = False
            raise
        finally:
            try:
                self._record(
                    {
                        "ts": round(time.time(), 3),
                        "episode": episode,
                        "idx": index,
                        "tool": tool,
                        "gap_s": None if gap is None else round(gap, 2),
                        "ms": int((time.monotonic() - started) * 1000),
                        "ok": ok,
                        "flags": flags,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                self._logger.debug("routing telemetry write failed: %s", type(exc).__name__)


def summarize(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Aggregate a routing JSONL file: how often episodes opened broad, and how often a broad read
    was followed by a narrower tool."""
    episodes: set[int] = set()
    first_tool: dict[int, str] = {}
    flag_counts: Counter[str] = Counter()
    total = 0
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            total += 1
            episodes.add(row["episode"])
            if row["idx"] == 0:
                first_tool[row["episode"]] = row["tool"]
            flag_counts.update(row.get("flags", []))
    first_counts = Counter(first_tool.values())
    return {
        "calls": total,
        "episodes": len(episodes),
        "first_call_by_tool": dict(first_counts),
        "flags": dict(flag_counts),
    }


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m tools.routing_telemetry ROUTING.jsonl", file=sys.stderr)
        return 2
    print(json.dumps(summarize(args[0]), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
