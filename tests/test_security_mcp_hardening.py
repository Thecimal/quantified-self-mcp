"""Adversarial MCP inputs: export symlinks, stored free text, numeric bounds, and error text.

Each test calls the real tool (directly, or through the protocol where the protocol matters) on a throwaway database.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ResourceError, ToolError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture
def srv(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALTH_DB_PATH", str(tmp_path / "health.db"))
    for name in ("server", "privacy", "tools.health", "tools.measurements", "tools.workouts"):
        sys.modules.pop(name, None)
    import server

    server._ensure_db(server.HEALTH_DB_PATH)  # what the server lifespan does at start-up
    return server


# -- export_health_data_csv ---------------------------------------------------------------------------------------


def _export_name(start="2026-01-01", end="2026-01-31"):
    return f"health_export_{start}_to_{end}.csv"


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="needs O_NOFOLLOW")
def test_export_refuses_to_follow_a_symlink_at_the_target(srv, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    exports = tmp_path / "exports"
    exports.mkdir()
    (exports / _export_name()).symlink_to(victim)
    with pytest.raises(ToolError, match=r"\[export_failed\]"):
        srv.export_health_data_csv(start_date="2026-01-01", end_date="2026-01-31")
    assert victim.read_text() == "precious"


def test_export_refuses_a_symlinked_exports_directory(srv, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "exports").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ToolError, match=r"\[export_failed\]"):
        srv.export_health_data_csv(start_date="2026-01-01", end_date="2026-01-31")
    assert list(elsewhere.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_export_file_is_owner_only_even_when_it_already_existed_world_readable(srv, tmp_path):
    exports = tmp_path / "exports"
    exports.mkdir()
    old = exports / _export_name()
    old.write_text("old")
    old.chmod(0o644)
    result = srv.export_health_data_csv(start_date="2026-01-01", end_date="2026-01-31")
    assert (Path(result.path).stat().st_mode & 0o777) == 0o600


# -- free text a client stores and a model later reads ---------------------------------------------------------------


@pytest.mark.parametrize("field", ["unit", "source", "source_type"])
def test_log_measurement_rejects_overlong_free_text(srv, field):
    with pytest.raises(ToolError, match=r"\[invalid_text\]"):
        srv.log_measurement(timestamp="2026-01-01T08:00:00", metric="steps", value=1, **{field: "A" * 5_000_000})


@pytest.mark.parametrize("bad", ["\x1b[2J", "a\x00b", "line\r\nFAKE", "‮evil"])
def test_log_measurement_rejects_control_characters(srv, bad):
    with pytest.raises(ToolError, match=r"\[invalid_text\]"):
        srv.log_measurement(timestamp="2026-01-01T08:00:00", metric="steps", value=1, source=bad)


def test_log_measurement_still_accepts_ordinary_sources(srv):
    row = srv.log_measurement(timestamp="2026-01-01T08:00:00", metric="steps", value=10, source="Apple Watch ⌚")
    assert row.measurement.source == "Apple Watch ⌚"


def test_workout_free_text_is_bounded_and_notes_may_have_newlines(srv):
    with pytest.raises(ToolError, match=r"\[invalid_text\]"):
        srv.log_workout_session(date="2026-01-01", activity_type="x" * 1_000_000, duration_minutes=5)
    with pytest.raises(ToolError, match=r"\[invalid_text\]"):
        srv.log_workout_session(date="2026-01-01", activity_type="run", duration_minutes=5, notes="n" * 100_000)
    with pytest.raises(ToolError, match=r"\[invalid_text\]"):
        srv.log_workout_session(date="2026-01-01", activity_type="run", duration_minutes=5, source="\x1b]0;pwn\x07")
    ok = srv.log_workout_session(date="2026-01-01", activity_type="run", duration_minutes=5, notes="felt good\nhills")
    assert ok.session.notes == "felt good\nhills"


def test_workout_date_is_stored_canonically_so_window_reads_find_it(srv):
    srv.log_workout_session(date="2026-3-5", activity_type="run", duration_minutes=5)
    found = srv.read_workout_sessions(start_date="2026-03-01", end_date="2026-03-31")
    assert found.count == 1 and found.sessions[0].date == "2026-03-05"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"duration_minutes": 10**9},
        {"duration_minutes": 2**70},
        {"duration_minutes": 5, "avg_heart_rate": -5},
        {"duration_minutes": 5, "max_heart_rate": 10**9},
        {"duration_minutes": 5, "start_time": "not a time"},
    ],
)
def test_workout_numbers_and_times_are_bounded(srv, kwargs):
    with pytest.raises(ToolError, match=r"\[invalid_"):
        srv.log_workout_session(date="2026-01-01", activity_type="run", **kwargs)


# -- unbounded loop sizes ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("days", [10**9, 2**70, 100_000])
def test_get_recent_changes_rejects_an_absurd_window(srv, days):
    with pytest.raises(ToolError, match=r"\[invalid_range\]"):
        srv.get_recent_changes(days=days)


@pytest.mark.parametrize("lag", [10**9, -(10**9), 2**70])
def test_find_metric_correlation_rejects_an_absurd_lag(srv, lag):
    with pytest.raises(ToolError, match=r"\[invalid_range\]"):
        srv.find_metric_correlation(metric_a="steps", metric_b="mood", lag_days=lag)


# -- error text -----------------------------------------------------------------------------------------------------


async def test_day_resource_does_not_return_raw_database_error_text(srv, tmp_path):
    async with Client(srv.mcp) as client:
        (tmp_path / "health.db").write_bytes(b"NOT A DATABASE " * 500)  # damaged after start-up
        with pytest.raises(Exception) as exc:
            await client.read_resource("health://day/2026-01-01")
    assert "not a database" not in str(exc.value).lower()
    assert str(tmp_path) not in str(exc.value)


def test_resource_error_type_is_unchanged(srv, tmp_path):
    (tmp_path / "health.db").write_bytes(b"NOT A DATABASE " * 500)
    with pytest.raises(ResourceError):
        srv.day_snapshot("2026-01-01")
