"""
Tests for tool-invocation telemetry (telemetry.py): every MCP call is recorded centrally, with an allowlisted,
privacy-safe record, and a telemetry failure never changes what a tool returns or raises.
"""

import asyncio
import json
import logging
import os
import stat
import sys
import tempfile
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import errors  # noqa: E402
import telemetry  # noqa: E402
from eval.agent.fixtures import FIXTURES, build_fixture  # noqa: E402
from eval.agent.runner import loaded_server  # noqa: E402
from telemetry import (  # noqa: E402
    ERROR_CATEGORIES,
    UNREGISTERED_TOOL,
    ToolInvocation,
    ToolTelemetry,
    ToolTelemetryMiddleware,
    error_category,
    safe_label,
    safe_tool_name,
)

SECRET = "SECRET-123"  # stands in for a health value / free text the caller typed; it must never be recorded
FIELDS = [
    "seq",
    "timestamp",
    "tool",
    "success",
    "duration_ms",
    "error_category",
    "request_id",
    "correlation_id",
    "evaluator_version",
]


class FakeClock:
    def __init__(self, *ticks):
        self.ticks = list(ticks)

    def __call__(self):
        return self.ticks.pop(0)


def build_server(recorder, clock=None):
    mcp = FastMCP("telemetry-test", mask_error_details=True)

    @mcp.tool
    def ok(value: str) -> dict:
        return {"echo": "fine"}

    @mcp.tool
    def rejects(value: str) -> dict:
        raise ToolError(f"[{errors.ERR_INVALID_DATE}] bad date, got {value!r}")

    @mcp.tool
    def odd_error(value: str) -> dict:
        raise ToolError(f"[{SECRET}] something with {value!r}")

    @mcp.tool
    def crashes(value: str) -> dict:
        raise RuntimeError(f"internal {value!r}")

    mcp.add_middleware(ToolTelemetryMiddleware(recorder, clock) if clock else ToolTelemetryMiddleware(recorder))
    return mcp


def call(mcp, name, arguments):
    async def go():
        async with Client(mcp) as client:
            return await client.call_tool(name, arguments, raise_on_error=False)

    return asyncio.run(go())


def calls(mcp, *steps):
    async def go():
        async with Client(mcp) as client:
            return [await client.call_tool(n, a, raise_on_error=False) for n, a in steps]

    return asyncio.run(go())


# ---- recording ------------------------------------------------------------------------------------------------


def test_a_successful_call_is_recorded_with_exactly_the_allowlisted_fields():
    recorder = ToolTelemetry()
    call(build_server(recorder), "ok", {"value": SECRET})
    (event,) = recorder.snapshot()
    assert list(event.to_dict()) == FIELDS
    assert (event.tool, event.success, event.error_category, event.seq) == ("ok", True, None, 1)
    assert event.timestamp.endswith("Z") and event.timestamp[:2] == "20"
    assert event.request_id is not None


def test_a_failed_call_records_its_error_category_and_the_tool_still_fails_as_before():
    recorder = ToolTelemetry()
    result = call(build_server(recorder), "rejects", {"value": "2024-13-45"})
    assert result.is_error
    (event,) = recorder.snapshot()
    assert (event.tool, event.success, event.error_category) == ("rejects", False, errors.ERR_INVALID_DATE)


def test_error_categories_are_a_closed_set_and_an_unknown_code_is_not_recorded():
    recorder = ToolTelemetry()
    mcp = build_server(recorder)
    calls(
        mcp,
        ("odd_error", {"value": "x"}),
        ("crashes", {"value": "x"}),
        ("ok", {"wrong": "x"}),
        ("not_a_tool_" + SECRET.lower().replace("-", "_"), {}),
    )
    events = recorder.snapshot()
    # FastMCP wraps an unexpected exception in a ToolError before the middleware sees it, so it is a tool_error here.
    assert [e.error_category for e in events] == ["tool_error", "tool_error", "invalid_arguments", "unknown_tool"]
    assert all(e.error_category in ERROR_CATEGORIES for e in events)


def test_an_unknown_tool_name_is_never_recorded():
    recorder = ToolTelemetry()
    typed = "my_" + SECRET.lower().replace("-", "_")
    call(build_server(recorder), typed, {})
    (event,) = recorder.snapshot()
    assert event.tool == UNREGISTERED_TOOL
    assert SECRET.lower().replace("-", "_") not in json.dumps(event.to_dict())


def test_duration_is_measured_with_the_clock_in_milliseconds():
    recorder = ToolTelemetry()
    call(build_server(recorder, FakeClock(10.0, 10.25)), "ok", {"value": "x"})
    assert recorder.snapshot()[0].duration_ms == 250.0


def test_a_failed_call_is_timed_too():
    recorder = ToolTelemetry()
    call(build_server(recorder, FakeClock(1.0, 1.5)), "rejects", {"value": "x"})
    assert recorder.snapshot()[0].duration_ms == 500.0


def test_a_clock_that_goes_backwards_records_zero_not_a_negative_duration():
    recorder = ToolTelemetry()
    call(build_server(recorder, FakeClock(5.0, 4.0)), "ok", {"value": "x"})
    assert recorder.snapshot()[0].duration_ms == 0.0


# ---- correlation ---------------------------------------------------------------------------------------------


def test_several_calls_are_ordered_and_carry_distinct_request_ids():
    recorder = ToolTelemetry()
    calls(build_server(recorder), ("ok", {"value": "a"}), ("rejects", {"value": "b"}), ("ok", {"value": "c"}))
    events = recorder.snapshot()
    assert [e.seq for e in events] == [1, 2, 3]
    assert [e.tool for e in events] == ["ok", "rejects", "ok"]
    assert len({e.request_id for e in events}) == 3


def test_the_correlation_and_evaluator_labels_group_calls_and_can_change_between_runs():
    recorder = ToolTelemetry()
    mcp = build_server(recorder)
    recorder.set_context(correlation_id="scenario_a", evaluator_version="1")
    calls(mcp, ("ok", {"value": "a"}), ("ok", {"value": "b"}))
    recorder.set_context(correlation_id="scenario_b", evaluator_version="2")
    call(mcp, "ok", {"value": "c"})
    got = [(e.correlation_id, e.evaluator_version) for e in recorder.snapshot()]
    assert got == [("scenario_a", "1")] * 2 + [("scenario_b", "2")]


def test_a_label_that_is_free_text_is_dropped_rather_than_stored():
    recorder = ToolTelemetry(correlation_id=f"my weight is {SECRET} kg", evaluator_version="v 1")
    assert (recorder.correlation_id, recorder.evaluator_version) == (None, None)
    recorder.set_context(correlation_id={"a": 1}, evaluator_version=True)
    assert (recorder.correlation_id, recorder.evaluator_version) == (None, None)
    assert safe_label("scenario_1.a:b-c") == "scenario_1.a:b-c"
    assert safe_label(7) == "7"
    assert safe_label("x" * 65) is None


# ---- privacy -------------------------------------------------------------------------------------------------


def test_no_argument_value_error_message_or_result_reaches_a_record_or_the_sink(tmp_path):
    sink = tmp_path / "t.jsonl"
    recorder = ToolTelemetry(sink_path=sink)
    mcp = build_server(recorder)
    calls(
        mcp,
        ("ok", {"value": SECRET}),
        ("rejects", {"value": SECRET}),
        ("odd_error", {"value": SECRET}),
        ("crashes", {"value": SECRET}),
        ("ok", {SECRET: 1}),
    )
    everything = json.dumps([e.to_dict() for e in recorder.snapshot()]) + sink.read_text()
    assert SECRET not in everything and SECRET.lower() not in everything
    assert len(sink.read_text().splitlines()) == 5


def test_record_revalidates_every_field_so_a_buggy_caller_cannot_inject_free_text():
    recorder = ToolTelemetry()
    event = recorder.record(
        tool=f"weight is {SECRET}",
        success=False,
        duration_seconds=0.01,
        error_category=f"failed on {SECRET}",
        request_id=f"user {SECRET}",
    )
    assert event.tool == UNREGISTERED_TOOL
    assert event.error_category == "internal_error"
    assert event.request_id is None
    assert SECRET not in json.dumps(event.to_dict())


def test_a_successful_record_never_carries_an_error_category():
    event = ToolTelemetry().record(tool="ok", success=True, duration_seconds=0, error_category="invalid_date")
    assert event.error_category is None


def test_error_category_uses_only_the_code_prefix_never_the_message():
    assert error_category(ToolError("[invalid_date] bad value 'SECRET-123'")) == "invalid_date"
    assert error_category(ToolError(f"[{SECRET}] x")) == "tool_error"
    assert error_category(ToolError("no code at all SECRET-123")) == "tool_error"
    assert error_category(ValueError(SECRET)) == "internal_error"
    assert error_category(asyncio.CancelledError()) == "cancelled"
    assert error_category(KeyboardInterrupt()) == "cancelled"


def test_every_error_code_the_server_defines_is_a_known_category():
    codes = {v for k, v in vars(errors).items() if k.startswith("ERR_") and isinstance(v, str)}
    assert codes and codes <= ERROR_CATEGORIES


def test_safe_tool_name_accepts_tool_names_and_replaces_anything_else():
    assert safe_tool_name("read_health_data") == "read_health_data"
    for bad in ("Read Health", "../etc/passwd", "a" * 65, "", None, 7, f"x {SECRET}"):
        assert safe_tool_name(bad) == UNREGISTERED_TOOL


def test_the_record_type_has_no_field_beyond_the_documented_ones():
    assert [f for f in ToolInvocation.__dataclass_fields__] == FIELDS


# ---- telemetry can never break a tool ------------------------------------------------------------------------


class BrokenRecorder(ToolTelemetry):
    def record(self, **kwargs):
        raise RuntimeError("recorder exploded")


def test_a_recorder_that_raises_does_not_change_a_successful_result():
    result = call(build_server(BrokenRecorder()), "ok", {"value": "x"})
    assert not result.is_error and result.structured_content == {"echo": "fine"}


def test_a_recorder_that_raises_does_not_change_a_tools_own_error():
    healthy = call(build_server(ToolTelemetry()), "rejects", {"value": "x"})
    broken = call(build_server(BrokenRecorder()), "rejects", {"value": "x"})
    assert broken.is_error and healthy.is_error
    assert broken.content[0].text == healthy.content[0].text


def test_a_clock_that_raises_does_not_break_the_call_or_the_record():
    def boom():
        raise RuntimeError("no clock")

    recorder = ToolTelemetry()
    result = call(build_server(recorder, boom), "ok", {"value": "x"})
    assert not result.is_error
    (event,) = recorder.snapshot()  # the call is still observed; only its duration is lost
    assert (event.tool, event.success, event.duration_ms) == ("ok", True, 0.0)


def test_an_unwritable_sink_keeps_the_in_memory_record_and_warns_once_without_the_error_text(tmp_path, caplog):
    bad = tmp_path / "missing_dir" / "t.jsonl"
    recorder = ToolTelemetry(sink_path=bad)
    mcp = build_server(recorder)
    with caplog.at_level(logging.WARNING, logger="quantified-self-mcp"):
        results = calls(mcp, ("ok", {"value": "a"}), ("ok", {"value": "b"}))
    assert not any(r.is_error for r in results)
    assert len(recorder.snapshot()) == 2
    warnings = [r for r in caplog.records if "telemetry" in r.getMessage().lower()]
    assert len(warnings) == 1
    assert "missing_dir" not in warnings[0].getMessage()


def test_an_exception_that_reaches_the_middleware_unwrapped_is_an_internal_error():
    recorder = ToolTelemetry()
    middleware = ToolTelemetryMiddleware(recorder)

    class Ctx:
        message = type("M", (), {"name": "ok"})()
        fastmcp_context = None

    async def call_next(_):
        raise RuntimeError(SECRET)

    with pytest.raises(RuntimeError):
        asyncio.run(middleware.on_call_tool(Ctx(), call_next))
    (event,) = recorder.snapshot()
    assert (event.success, event.error_category) == (False, "internal_error")
    assert SECRET not in json.dumps(event.to_dict())


def test_a_context_that_cannot_give_a_request_id_costs_only_the_id():
    class Context:
        @property
        def request_id(self):
            raise RuntimeError("no id")

    class Message:
        name = "ok"

    class Ctx:
        message = Message()
        fastmcp_context = Context()

    recorder = ToolTelemetry()
    middleware = ToolTelemetryMiddleware(recorder)

    async def call_next(_):
        return "result"

    assert asyncio.run(middleware.on_call_tool(Ctx(), call_next)) == "result"
    (event,) = recorder.snapshot()
    assert (event.tool, event.success, event.request_id) == ("ok", True, None)


def test_the_tools_own_exception_is_reraised_unchanged():
    middleware = ToolTelemetryMiddleware(ToolTelemetry())
    original = ToolError("[invalid_date] x")

    class Ctx:
        message = type("M", (), {"name": "ok"})()
        fastmcp_context = None

    async def call_next(_):
        raise original

    with pytest.raises(ToolError) as caught:
        asyncio.run(middleware.on_call_tool(Ctx(), call_next))
    assert caught.value is original


# ---- storage -------------------------------------------------------------------------------------------------


def test_the_in_memory_buffer_is_bounded_and_keeps_the_newest_calls():
    recorder = ToolTelemetry(max_events=3)
    for _ in range(5):
        recorder.record(tool="ok", success=True, duration_seconds=0)
    assert [e.seq for e in recorder.snapshot()] == [3, 4, 5]


def test_the_sink_is_off_unless_the_environment_names_a_file(monkeypatch):
    monkeypatch.delenv(telemetry.TELEMETRY_PATH_ENV, raising=False)
    assert ToolTelemetry.from_env()._sink_path is None
    monkeypatch.setenv(telemetry.TELEMETRY_PATH_ENV, "/tmp/x.jsonl")
    assert ToolTelemetry.from_env()._sink_path == Path("/tmp/x.jsonl")


def test_the_sink_writes_one_json_line_per_call_with_owner_only_permissions(tmp_path):
    sink = tmp_path / "t.jsonl"
    recorder = ToolTelemetry(sink_path=sink)
    calls(build_server(recorder), ("ok", {"value": "a"}), ("rejects", {"value": "b"}))
    lines = [json.loads(line) for line in sink.read_text().splitlines()]
    assert [line["tool"] for line in lines] == ["ok", "rejects"]
    assert all(sorted(line) == sorted(FIELDS) for line in lines)
    if os.name == "posix":
        assert stat.S_IMODE(sink.stat().st_mode) == 0o600


# ---- the real server -----------------------------------------------------------------------------------------


def test_the_real_server_observes_its_tools_without_any_tool_being_changed():
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "health.db"
        build_fixture(FIXTURES["complete"], db, __import__("datetime").date.today())
        with loaded_server(db) as server:

            async def go():
                async with Client(server.mcp) as client:
                    names = [t.name for t in await client.list_tools()]
                    await client.call_tool("get_data_status", {}, raise_on_error=False)
                    await client.call_tool(
                        "get_metric_history", {"metric": "steps", "start_date": "nope"}, raise_on_error=False
                    )
                    return names

            names = asyncio.run(go())
            events = server.tool_telemetry.snapshot()
    assert [e.tool for e in events] == ["get_data_status", "get_metric_history"]
    assert events[0].success and not events[1].success
    assert events[1].error_category in ERROR_CATEGORIES
    assert {e.tool for e in events} <= set(names)
