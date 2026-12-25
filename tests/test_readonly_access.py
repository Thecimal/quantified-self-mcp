"""Schema setup happens at server start-up, and read tools cannot write (SEC-029, SEC-030).

Everything runs on throwaway databases under tmp_path, against real SQLite behaviour.
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from fastmcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logic  # noqa: E402

READ_TOOLS = {
    "read_health_data": {},
    "read_measurements": {"metric": "steps"},
    "aggregate_measurements": {"date": "2026-01-10"},
    "get_metric_provenance": {"metric": "steps", "date": "2026-01-10"},
    "read_workout_sessions": {},
    "get_data_status": {},
    "get_import_status": {},
    "get_metric_history": {"metric": "steps"},
    "get_baseline": {"metric": "steps"},
    "calculate_metric_trend": {"metric": "steps"},
    "detect_metric_anomalies": {"metric": "steps"},
    "find_metric_correlation": {"metric_a": "steps", "metric_b": "mood"},
    "compare_metric_periods": {
        "metric": "steps",
        "period_a_start": "2026-01-01",
        "period_a_end": "2026-01-05",
        "period_b_start": "2026-01-06",
        "period_b_end": "2026-01-10",
    },
    "get_recent_changes": {},
    "explain_metric_change": {"metric": "workout_minutes", "date": "2026-01-10"},
}
# export_health_data_csv writes a file, not the database, so it is here rather than in READ_TOOLS.
OTHER_TOOLS = {"export_health_data_csv", "log_daily_metric", "clear_metric", "log_measurement", "log_workout_session"}


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALTH_DB_PATH", str(tmp_path / "health.db"))
    monkeypatch.delenv("HEALTH_DB_PASSPHRASE", raising=False)
    monkeypatch.setenv("HEALTH_PRIVATE_FIELDS", "")
    for name in ("server", "privacy", "tools.health", "tools.measurements", "tools.workouts"):
        sys.modules.pop(name, None)
    import server

    return server


def _make_db(path: Path) -> Path:
    with closing(logic.connect_writable(path)) as conn:
        logic.ensure_schema(conn)
        conn.execute("INSERT INTO measurements (timestamp, metric, value) VALUES ('2026-01-10T08:00:00','steps',5)")
        conn.commit()
    return path


def _steps(path: Path) -> list[float]:
    with logic.readonly_connection(path) as conn:
        return [row[0] for row in conn.execute("SELECT value FROM daily_metrics WHERE metric = 'steps'")]


async def test_startup_initializes_the_schema(server):
    assert not server.HEALTH_DB_PATH.exists()
    async with Client(server.mcp):
        with logic.readonly_connection(server.HEALTH_DB_PATH) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == logic.SCHEMA_VERSION


async def test_startup_fails_on_a_database_it_cannot_initialize(server):
    server.HEALTH_DB_PATH.write_bytes(b"not a database" * 100)
    with pytest.raises(Exception, match="not a database"):
        async with Client(server.mcp):
            pass


async def test_read_tools_run_no_ddl_and_cannot_write(server, monkeypatch):
    """SQLite's authorizer sees every action a statement would take, so this records any write or DDL that any
    read tool attempts, on any connection it opens. Every connection must be read-only."""
    statements: list[int] = []
    opened: list[str] = []
    forbidden = {
        getattr(sqlite3, f"SQLITE_{name}")
        for name in (
            "INSERT", "UPDATE", "DELETE", "ALTER_TABLE", "CREATE_TABLE", "CREATE_INDEX", "CREATE_TRIGGER",
            "DROP_TABLE", "DROP_INDEX", "DROP_TRIGGER",
        )
    }  # fmt: skip
    real_connect = sqlite3.connect

    def spy(database, *args, **kwargs):
        opened.append(str(database))
        conn = real_connect(database, *args, **kwargs)
        conn.set_authorizer(lambda action, *_: (statements.append(action), sqlite3.SQLITE_OK)[1])
        return conn

    async with Client(server.mcp) as client:
        assert {t.name for t in await client.list_tools()} == set(READ_TOOLS) | OTHER_TOOLS
        await client.call_tool("log_measurement", {"timestamp": "2026-01-10", "metric": "steps", "value": 5})
        monkeypatch.setattr(sqlite3, "connect", spy)
        for name, args in READ_TOOLS.items():
            await client.call_tool(name, args)
        await client.read_resource("health://day/2026-01-10")

    assert opened and all(target.endswith("?mode=ro") for target in opened), opened
    assert not forbidden & set(statements)


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO measurements (timestamp, metric, value) VALUES ('2026-01-11', 'steps', 1)",
        "UPDATE measurements SET value = 99",
        "DELETE FROM measurements",
        "CREATE TABLE sneaky (x)",
        "CREATE TEMP TABLE sneaky (x)",
        "CREATE TRIGGER sneaky AFTER INSERT ON measurements BEGIN SELECT 1; END",
        "DROP TRIGGER trg_measurements_ai",
    ],
)
def test_read_connection_refuses_every_write(tmp_path, sql):
    db = _make_db(tmp_path / "health.db")
    with logic.readonly_connection(db) as conn:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute(sql)
    assert _steps(db) == [5]


def test_mode_ro_still_refuses_writes_if_query_only_is_switched_off(tmp_path):
    db = _make_db(tmp_path / "health.db")
    with logic.readonly_connection(db) as conn:
        conn.execute("PRAGMA query_only = OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM measurements")


def test_read_connection_does_not_create_a_missing_database(tmp_path):
    with pytest.raises(sqlite3.OperationalError), logic.readonly_connection(tmp_path / "absent.db"):
        pass
    assert not list(tmp_path.iterdir())


def test_read_connection_is_closed_when_the_caller_raises(tmp_path):
    db = _make_db(tmp_path / "health.db")
    with pytest.raises(KeyError), logic.readonly_connection(db) as conn:
        raise KeyError("boom")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")


def test_encrypted_read_connection_reads_and_refuses_writes(tmp_path, monkeypatch):
    pytest.importorskip("sqlcipher3")
    monkeypatch.setenv("HEALTH_DB_PASSPHRASE", "correct horse's battery")
    db = _make_db(tmp_path / "health.db")
    assert not db.read_bytes().startswith(b"SQLite format 3")
    assert _steps(db) == [5]
    with logic.readonly_connection(db) as conn, pytest.raises(logic.db_error_types()):
        conn.execute("DELETE FROM measurements")


def test_concurrent_initialization_of_one_database(tmp_path):
    db = tmp_path / "health.db"

    def start(_):
        with closing(logic.connect_writable(db)) as conn:
            logic.ensure_schema(conn)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(start, range(24)))
    with logic.readonly_connection(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == logic.SCHEMA_VERSION


def test_a_reader_is_not_blocked_by_an_open_write_transaction(tmp_path):
    db = _make_db(tmp_path / "health.db")
    with closing(logic.connect_writable(db)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO measurements (timestamp, metric, value) VALUES ('2026-01-10','steps',1)")
        assert _steps(db) == [5]  # the last committed state, without waiting
        writer.commit()
    assert _steps(db) == [6]


async def test_parallel_reads_and_writes_all_succeed(server):
    async with Client(server.mcp) as client:
        write = {"timestamp": "2026-01-10", "metric": "steps", "value": 1}
        calls = [client.call_tool("log_measurement", write) for _ in range(10)]
        calls += [client.call_tool("read_health_data", {}) for _ in range(20)]
        await asyncio.gather(*calls)
    assert _steps(server.HEALTH_DB_PATH) == [10]


def test_write_check_leaves_a_healthy_database_alone_and_restores_missing_triggers(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "health.db")
    calls = []
    real = logic.ensure_schema
    monkeypatch.setattr(logic, "ensure_schema", lambda conn: (calls.append(1), real(conn)))
    with closing(logic.connect_writable(db)) as conn:
        logic.ensure_write_ready(conn)
        assert not calls
        logic.db_invariant.drop_triggers(conn)  # as if a bulk import had been killed here
        logic.ensure_write_ready(conn)
        assert calls == [1]
        conn.execute("INSERT INTO measurements (timestamp, metric, value) VALUES ('2026-01-10','steps',2)")
        conn.commit()
    assert _steps(db) == [7]


async def test_startup_migrates_an_old_database(server):
    with closing(sqlite3.connect(server.HEALTH_DB_PATH)) as conn:
        conn.executescript(logic.HEALTH_SCHEMA)
        conn.execute("INSERT INTO daily_metrics (date, steps) VALUES ('2026-01-10', 42)")
        conn.commit()
    async with Client(server.mcp):
        assert _steps(server.HEALTH_DB_PATH) == [42]
