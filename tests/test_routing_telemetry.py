"""Routing telemetry records tool-call order, flags likely routing misses, and never logs arguments."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat

import pytest
from fastmcp import Client, FastMCP

from tools.routing_telemetry import RoutingTelemetryMiddleware

SENTINEL = "weight_kg-2031-01-07-SENTINEL"


def _server(logger, jsonl_path=None):
    mcp = FastMCP("t")
    mcp.add_middleware(RoutingTelemetryMiddleware(logger, jsonl_path=jsonl_path))

    @mcp.tool
    def read_health_data(start_date: str = "") -> dict:
        return {"ok": True}

    @mcp.tool
    def get_metric_history(metric: str) -> dict:
        return {"ok": True}

    @mcp.tool
    def get_data_status() -> dict:
        return {"ok": True}

    @mcp.tool
    def boom(x: str) -> dict:
        raise ValueError("internal detail that must not be logged")

    return mcp


def _run(mcp, calls):
    async def go():
        async with Client(mcp) as client:
            for name, args in calls:
                try:
                    await client.call_tool(name, args)
                except Exception:
                    pass

    asyncio.run(go())


def _lines(path):
    return [json.loads(x) for x in path.read_text().splitlines()]


def test_first_call_broad_and_broad_then_narrow_are_flagged(tmp_path):
    log = tmp_path / "r.jsonl"
    _run(
        _server(logging.getLogger("t1"), log),
        [("read_health_data", {}), ("get_metric_history", {"metric": "steps"})],
    )
    rows = _lines(log)
    assert [r["tool"] for r in rows] == ["read_health_data", "get_metric_history"]
    assert [r["idx"] for r in rows] == [0, 1]
    assert rows[0]["flags"] == ["first_call_broad"]
    assert rows[1]["flags"] == ["broad_then_narrow"]


def test_routing_by_the_book_has_no_flags(tmp_path):
    log = tmp_path / "r.jsonl"
    _run(
        _server(logging.getLogger("t2"), log),
        [("get_data_status", {}), ("read_health_data", {}), ("get_data_status", {})],
    )
    assert all(r["flags"] == [] for r in _lines(log))


def test_arguments_and_error_text_are_never_logged(tmp_path, caplog):
    log = tmp_path / "r.jsonl"
    with caplog.at_level(logging.INFO):
        _run(
            _server(logging.getLogger("t3"), log),
            [("get_metric_history", {"metric": SENTINEL}), ("boom", {"x": SENTINEL})],
        )
    # Only this middleware's own output is under test; FastMCP logs a failing tool's traceback itself.
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name == "t3")
    assert "tool_call tool=boom" in ours
    blob = log.read_text() + ours
    assert SENTINEL not in blob
    assert "internal detail" not in blob
    rows = _lines(log)
    assert rows[1]["tool"] == "boom" and rows[1]["ok"] is False


def test_log_line_goes_to_logger_without_jsonl(caplog):
    with caplog.at_level(logging.INFO):
        _run(_server(logging.getLogger("t4")), [("read_health_data", {})])
    assert "tool_call tool=read_health_data" in caplog.text
    assert "first_call_broad" in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_jsonl_is_owner_only(tmp_path):
    log = tmp_path / "r.jsonl"
    _run(_server(logging.getLogger("t5"), log), [("get_data_status", {})])
    assert stat.S_IMODE(log.stat().st_mode) == 0o600


def test_unwritable_log_does_not_break_the_tool_call(tmp_path):
    bad = tmp_path / "no-such-dir" / "r.jsonl"
    result = {}

    async def go():
        async with Client(_server(logging.getLogger("t6"), bad)) as client:
            result["r"] = await client.call_tool("get_data_status", {})

    asyncio.run(go())
    assert result["r"].data == {"ok": True}


def test_idle_gap_starts_a_new_episode(tmp_path, monkeypatch):
    import tools.routing_telemetry as rt

    clock = {"t": 1000.0}
    monkeypatch.setattr(rt.time, "monotonic", lambda: clock["t"])
    log = tmp_path / "r.jsonl"
    mcp = _server(logging.getLogger("t7"), log)

    async def go():
        async with Client(mcp) as client:
            await client.call_tool("read_health_data", {})
            clock["t"] += 5
            await client.call_tool("get_metric_history", {"metric": "steps"})
            clock["t"] += rt.EPISODE_IDLE_SECONDS + 1
            await client.call_tool("read_health_data", {})
            clock["t"] += rt.WINDOW_SECONDS + 1
            await client.call_tool("get_metric_history", {"metric": "steps"})

    asyncio.run(go())
    rows = _lines(log)
    assert [r["episode"] for r in rows] == [1, 1, 2, 2]
    assert [r["idx"] for r in rows] == [0, 1, 0, 1]
    assert [r["flags"] for r in rows] == [
        ["first_call_broad"],
        ["broad_then_narrow"],
        ["first_call_broad"],
        [],  # narrow call arrived after WINDOW_SECONDS: not counted as a wasted call
    ]

    out = rt.summarize(log)
    assert out["calls"] == 4
    assert out["episodes"] == 2
    assert out["first_call_by_tool"] == {"read_health_data": 2}
    assert out["flags"] == {"first_call_broad": 2, "broad_then_narrow": 1}
