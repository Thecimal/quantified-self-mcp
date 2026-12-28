"""An interrupted write must not leave daily_metrics permanently behind measurements (SEC-002).

Temporary databases and synthetic data only.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import db.invariant as invariant  # noqa: E402
import logic  # noqa: E402

ROWS = [
    {"timestamp": "2026-01-10T08:00:00", "metric": "steps", "value": 100.0, "source": "watch"},
    {"timestamp": "2026-01-10T09:00:00", "metric": "steps", "value": 200.0, "source": "watch"},
    {"timestamp": "2026-01-10T09:00:00", "metric": "steps", "value": 900.0, "source": "phone"},
    {"timestamp": "2026-01-10T07:00:00", "metric": "hrv_ms", "value": 40.0, "source": "watch", "hrv_algorithm": "sdnn"},
    {
        "timestamp": "2026-01-10T07:30:00",
        "metric": "hrv_ms",
        "value": 90.0,
        "source": "watch",
        "hrv_algorithm": "rmssd",
    },
    {"timestamp": "2026-01-11T08:00:00", "metric": "steps", "value": 50.0, "source": "watch"},
]


@pytest.fixture
def path(tmp_path, monkeypatch):
    monkeypatch.delenv("HEALTH_DB_PASSPHRASE", raising=False)
    db = tmp_path / "health.db"
    with closing(logic.connect_writable(db)) as conn:
        logic.ensure_schema(conn)
        invariant.set_source_priority(conn, "steps", ["watch", "phone"])
        logic.import_measurements(conn, "imp", ROWS)
    return db


def _initialize(path):
    with closing(logic.connect_writable(path)) as conn:
        logic.ensure_schema(conn)


def _execute(path, sql):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(sql)
        conn.commit()


def _snapshot(path, table):
    columns = "*"
    if table == "daily_metrics":  # everything but aggregated_at
        columns = (
            "date, metric, value, raw_measurement_count, aggregation_method, resolved_source, source_count, "
            "resolution, hrv_algorithm"
        )
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(f"SELECT {columns} FROM {table} ORDER BY 1, 2, 3").fetchall()


def _status(path):
    with logic.readonly_connection(path) as conn:
        return invariant.verify(conn)["status"]


DAMAGE = {
    "missing row": "DELETE FROM daily_metrics WHERE metric = 'steps' AND date = '2026-01-10'",
    "stale value": "UPDATE daily_metrics SET value = 1 WHERE metric = 'steps'",
    "stale source": "UPDATE daily_metrics SET resolved_source = 'phone' WHERE metric = 'steps'",
    "stale algorithm": "UPDATE daily_metrics SET hrv_algorithm = 'unknown' WHERE metric = 'hrv_ms'",
    "orphaned row": "INSERT INTO daily_metrics (date, metric, value, raw_measurement_count, aggregation_method, "
    "aggregated_at) VALUES ('2025-01-01', 'steps', 1, 1, 'sum', 'x')",
}


@pytest.mark.parametrize("sql", DAMAGE.values(), ids=DAMAGE.keys())
def test_damage_is_detected_and_repaired_exactly_once(path, sql):
    good, raw = _snapshot(path, "daily_metrics"), _snapshot(path, "measurements")
    _execute(path, sql)
    with logic.readonly_connection(path) as conn:
        assert invariant.needs_recovery(conn)

    _initialize(path)
    assert _snapshot(path, "daily_metrics") == good
    assert _snapshot(path, "measurements") == raw
    assert _status(path) == "ok"

    stamped = _snapshot_stamps(path)
    _initialize(path)
    assert _snapshot_stamps(path) == stamped


def _snapshot_stamps(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT rowid, aggregated_at FROM daily_metrics ORDER BY rowid").fetchall()


def test_source_priority_and_hrv_statistics_survive_recovery(path):
    _execute(path, "DELETE FROM daily_metrics")
    _initialize(path)
    with closing(sqlite3.connect(path)) as conn:
        steps = conn.execute(
            "SELECT value, resolved_source, resolution FROM daily_metrics "
            "WHERE metric = 'steps' AND date = '2026-01-10'"
        ).fetchone()
        hrv = conn.execute("SELECT value, hrv_algorithm FROM daily_metrics WHERE metric = 'hrv_ms'").fetchall()
    assert steps == (300.0, "watch", "priority")
    assert hrv in ([(40.0, "sdnn")], [(90.0, "rmssd")])  # one statistic, never their mean


def test_a_consistent_database_is_not_rebuilt(path, monkeypatch):
    with closing(logic.connect_writable(path)) as conn:  # inexact floats written through the triggers
        for i, value in enumerate([0.1, 0.2, 0.3, 1e9, 0.7]):
            logic.insert_measurement(conn, f"2026-02-01T{20 - i:02d}:00:00", "heart_rate", value)

    def fail(_conn):
        raise AssertionError("rebuilt a consistent database")

    monkeypatch.setattr(invariant, "_rebuild", fail)
    monkeypatch.setattr(invariant, "recover", fail)
    _initialize(path)


def test_rows_that_cannot_be_projected_do_not_block_initialization(path):
    with closing(logic.connect_writable(path)) as conn:
        conn.execute("INSERT INTO measurements (timestamp, metric, value) VALUES ('not a date', 'steps', 1)")
        conn.execute("DELETE FROM aggregation_rules WHERE metric = 'hrv_ms'")
        conn.commit()
    _execute(path, "DELETE FROM daily_metrics WHERE metric = 'steps'")
    _initialize(path)
    with closing(sqlite3.connect(path)) as conn:
        assert not invariant.needs_recovery(conn)
        assert conn.execute("SELECT count(*) FROM daily_metrics WHERE metric = 'hrv_ms'").fetchone() == (1,)


@pytest.mark.parametrize("failure", ["error", "interrupt", "incomplete"])
def test_a_failed_recovery_changes_nothing(path, monkeypatch, failure):
    _execute(path, "UPDATE daily_metrics SET value = 12345 WHERE metric = 'steps'")
    damaged = _snapshot(path, "daily_metrics")

    def broken(conn):
        conn.execute("DELETE FROM daily_metrics")  # the rebuild fails half-way
        if failure == "error":
            raise sqlite3.OperationalError("disk I/O error at /home/someone/health.db")
        if failure == "interrupt":
            raise KeyboardInterrupt

    monkeypatch.setattr(invariant, "_rebuild", broken)
    expected = KeyboardInterrupt if failure == "interrupt" else invariant.ProjectionRecoveryError
    with pytest.raises(expected) as caught:
        _initialize(path)
    assert "/home" not in str(caught.value)
    assert _snapshot(path, "daily_metrics") == damaged


def test_hard_kill_between_commit_and_rebuild_is_repaired_on_next_initialization(path):
    # os._exit runs no rollback, finally block or connection close, like a killed process.
    script = f"""
import os, sys
sys.path.insert(0, {str(ROOT)!r})
import db.invariant as invariant, logic
invariant.repair = lambda conn: os._exit(9)
conn = logic.connect_writable({str(path)!r})
logic.import_measurements(conn, "other", [{{"timestamp": "2026-03-01T08:00:00", "metric": "steps", "value": 7}}])
"""
    assert subprocess.run([sys.executable, "-c", script], timeout=60).returncode == 9
    raw = _snapshot(path, "measurements")
    assert _status(path) == "mismatch"
    assert _status(path) == "mismatch"  # reading does not repair

    _initialize(path)
    assert _status(path) == "ok"
    assert _snapshot(path, "measurements") == raw
    assert ("2026-03-01", "steps", 7.0) in [row[:3] for row in _snapshot(path, "daily_metrics")]


def test_kill_with_the_triggers_down_is_repaired_by_the_next_write_check(path):
    with closing(logic.connect_writable(path)) as conn:
        invariant.drop_triggers(conn)
        conn.execute("INSERT INTO measurements (timestamp, metric, value) VALUES ('2026-03-01T08:00:00','steps',7)")
        conn.commit()
    with closing(logic.connect_writable(path)) as conn:
        logic.ensure_write_ready(conn)
    assert _status(path) == "ok"


def test_read_only_connections_cannot_recover(path):
    _execute(path, "DELETE FROM daily_metrics")
    with logic.readonly_connection(path) as conn:
        with pytest.raises(invariant.ProjectionRecoveryError):
            invariant.recover(conn)
    assert _snapshot(path, "daily_metrics") == []


def test_recovery_waits_for_a_running_import(path, monkeypatch):
    """Mid-import the database looks inconsistent. Initialization must wait, then find nothing to rebuild."""
    if logic.fcntl is None:
        pytest.skip("no import lock on this platform")
    committed, release, errors, rebuilds = threading.Event(), threading.Event(), [], []
    real_repair, real_rebuild = invariant.repair, invariant._rebuild

    def paused_repair(conn):
        committed.set()
        assert release.wait(30)
        return real_repair(conn)

    def counted_rebuild(conn):
        rebuilds.append(threading.current_thread().name)
        real_rebuild(conn)

    def run(target):
        try:
            target()
        except BaseException as exc:  # surfaced below
            errors.append(exc)

    def importer():
        with closing(logic.connect_writable(path)) as conn:
            logic.import_measurements(
                conn, "other", [{"timestamp": "2026-03-01T08:00:00", "metric": "steps", "value": 7}]
            )

    monkeypatch.setattr(invariant, "repair", paused_repair)
    monkeypatch.setattr(invariant, "_rebuild", counted_rebuild)
    first = threading.Thread(target=run, args=(importer,), name="import")
    second = threading.Thread(target=run, args=(lambda: _initialize(path),), name="init")
    first.start()
    assert committed.wait(30)
    second.start()
    second.join(1)
    assert second.is_alive()  # blocked on the import lock
    release.set()
    first.join(30)
    second.join(30)
    assert not errors and not first.is_alive() and not second.is_alive()
    assert rebuilds == ["import"]
    assert _status(path) == "ok"


def test_concurrent_writes_and_recoveries_stay_consistent(path):
    errors = []
    _execute(path, "DELETE FROM daily_metrics")

    def run(target):
        try:
            target()
        except BaseException as exc:  # surfaced below
            errors.append(exc)

    def writer():
        with closing(logic.connect_writable(path)) as conn:
            for minute in range(30):
                logic.insert_measurement(conn, f"2026-04-01T08:{minute:02d}:00", "steps", 1)

    threads = [threading.Thread(target=run, args=(t,)) for t in [writer, writer] + [lambda: _initialize(path)] * 3]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not errors and not any(t.is_alive() for t in threads)
    assert _status(path) == "ok"
    assert ("2026-04-01", "steps", 60.0) in [row[:3] for row in _snapshot(path, "daily_metrics")]
