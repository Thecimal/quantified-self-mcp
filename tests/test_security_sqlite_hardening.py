"""SQLite data protection: file permissions, backup and restore atomicity, the v7 migration, and import locking.

Everything runs on throwaway databases under tmp_path.
"""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logic  # noqa: E402
from db import backup  # noqa: E402
from init_db import init_health_db  # noqa: E402

SAMPLE_CSV = Path(__file__).resolve().parent.parent / "sample_data" / "health_sample.csv"
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


@posix_only
def test_a_new_database_and_its_wal_files_are_owner_only_whatever_the_umask(tmp_path):
    old = os.umask(0o022)
    try:
        db = tmp_path / "health.db"
        with closing(logic.connect_writable(db)) as conn:
            logic.ensure_schema(conn)
            conn.execute("INSERT INTO measurements (timestamp, metric, value) VALUES ('2026-01-01T08:00:00','steps',1)")
            conn.commit()
            for suffix in ("", "-wal", "-shm"):
                if Path(str(db) + suffix).exists():
                    assert _mode(Path(str(db) + suffix)) == 0o600, suffix
    finally:
        os.umask(old)


@posix_only
def test_an_existing_database_keeps_the_mode_its_owner_gave_it(tmp_path):
    db = tmp_path / "health.db"
    sqlite3.connect(db).close()
    db.chmod(0o640)
    with closing(logic.connect_writable(db)) as conn:
        logic.ensure_schema(conn)
    assert _mode(db) == 0o640


def _seed(path: Path) -> Path:
    init_health_db(SAMPLE_CSV, path, replace=False)
    return path


@posix_only
def test_restored_database_and_the_copy_kept_aside_are_owner_only(tmp_path):
    old = os.umask(0o022)
    try:
        db = _seed(tmp_path / "health.db")
        db.chmod(0o644)
        backup_file = tmp_path / "b.db"
        backup.create_backup(db, backup_file)
        facts = backup.restore_backup(backup_file, db)
    finally:
        os.umask(old)
    assert _mode(db) == 0o600
    assert _mode(Path(facts["previous_database"])) == 0o600


def test_backup_never_overwrites_a_file_that_appears_after_the_check(tmp_path, monkeypatch):
    db = _seed(tmp_path / "health.db")
    dest = tmp_path / "b.db"
    real_check = backup._check_database

    def check_then_race(path):
        facts = real_check(path)
        dest.write_text("someone else's file")  # appears after create_backup's dest.exists() check
        return facts

    monkeypatch.setattr(backup, "_check_database", check_then_race)
    with pytest.raises(backup.BackupError, match="already exists"):
        backup.create_backup(db, dest)
    assert dest.read_text() == "someone else's file"


def test_a_crash_during_restore_never_leaves_the_database_path_empty(tmp_path, monkeypatch):
    db = _seed(tmp_path / "health.db")
    backup_file = tmp_path / "b.db"
    backup.create_backup(db, backup_file)
    with closing(logic.connect_writable(db)) as conn:
        conn.execute("INSERT INTO measurements (timestamp, metric, value) VALUES ('2026-09-01T08:00:00','steps',777)")
        conn.commit()
    real_replace = os.replace
    seen_missing = []

    def replace(src, dst, *a, **k):
        if Path(dst) == db:
            seen_missing.append(not db.exists())
            raise OSError("simulated crash at the swap")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(backup.BackupError):
        backup.restore_backup(backup_file, db)
    assert seen_missing == [False], "db_path must still exist at the moment of the swap"
    with closing(logic.connect_writable(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM measurements WHERE value = 777").fetchone()[0] == 1
    assert not list(tmp_path.glob("health.db.pre-restore-*")), "a failed restore must not leave aside copies behind"


def test_v7_migration_is_rerunnable_after_an_interruption(tmp_path):
    """SEC-004: the migration moved the wide table aside, then died before user_version advanced."""
    db = tmp_path / "health.db"
    with closing(logic.connect_writable(db)) as conn:
        logic.ensure_schema(conn)
        conn.execute("INSERT INTO measurements (timestamp, metric, value) VALUES ('2026-01-01T08:00:00','steps',5)")
        conn.commit()
        conn.execute("PRAGMA user_version = 6")  # as if v7 had completed its work but never recorded it
    with closing(logic.connect_writable(db)) as conn:
        logic.ensure_schema(conn)  # used to raise OperationalError: no such column: steps
        assert conn.execute("PRAGMA user_version").fetchone()[0] == logic.SCHEMA_VERSION
        assert conn.execute("SELECT value FROM daily_metrics WHERE metric='steps'").fetchone()[0] == 5


def _import_worker(db: str, barrier, out):
    with closing(logic.connect_writable(db)) as conn:
        rows = [
            {"timestamp": f"2026-02-{d:02d}T08:00:00", "metric": "steps", "value": 100.0, "source": "src"}
            for d in range(1, 29)
        ]
        barrier.wait()
        out.put(logic.import_measurements(conn, "same-importer", rows)["added"])


@pytest.mark.skipif(sys.platform == "win32", reason="needs fcntl")
def test_two_simultaneous_imports_of_the_same_rows_do_not_double_them(tmp_path):
    db = tmp_path / "health.db"
    with closing(logic.connect_writable(db)) as conn:
        logic.ensure_schema(conn)
    ctx = multiprocessing.get_context("fork")
    barrier, out = ctx.Barrier(2), ctx.Queue()
    procs = [ctx.Process(target=_import_worker, args=(str(db), barrier, out)) for _ in range(2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    added = sorted(out.get() for _ in procs)
    with closing(logic.connect_writable(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM measurements").fetchone()[0] == 28
    assert added == [0, 28]
