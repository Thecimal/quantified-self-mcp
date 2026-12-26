import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import doctor
from init_db import init_health_db
from logic import connect_writable, ensure_schema

SAMPLE_CSV = Path(__file__).resolve().parent.parent / "sample_data" / "health_sample.csv"


def _make_db(tmp_path: Path, with_data: bool) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "health.db"
    # Built with the real importer / schema so this can't drift from what the tools actually write.
    if with_data:
        init_health_db(SAMPLE_CSV, db_path, replace=True)
    else:
        conn = connect_writable(db_path)
        ensure_schema(conn)
        conn.close()
    return db_path


def test_check_python_current_interpreter(capsys):
    report = doctor.Report()
    doctor.check_python(report)
    assert not report.failed
    assert capsys.readouterr().out.startswith("PASS")


def test_missing_database_is_a_first_run_warning(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(doctor, "find_server_command", lambda: "/x/quantified-self-mcp")
    db_path = tmp_path / "data" / "health.db"
    assert doctor.main(["--db-path", str(db_path)]) == 0
    out = capsys.readouterr().out
    assert "expected on a first run" in out
    assert "quantified-self-init-db --demo" in out
    assert "FAIL" not in out
    assert not db_path.exists() and not db_path.parent.exists(), "the doctor only reads"


def test_main_runs_end_to_end(tmp_path, monkeypatch, capsys):
    db_path = _make_db(tmp_path, with_data=True)
    monkeypatch.setattr(doctor, "HEALTH_DB", db_path)
    monkeypatch.setattr(doctor, "find_server_command", lambda: "/x/quantified-self-mcp")
    assert doctor.main([]) == 0
    out = capsys.readouterr().out
    assert "Next step:" in out
    assert "Database contains 30 days" in out
    assert f"Schema version {doctor.SCHEMA_VERSION}" in out
    assert "FAIL" not in out


def test_empty_database_warns(tmp_path, capsys):
    db_path = _make_db(tmp_path, with_data=False)
    doctor.main(["--db-path", str(db_path)])
    assert "WARN  Database contains 0 days" in capsys.readouterr().out


def test_unreadable_database_fails_without_quoting_it(tmp_path, capsys):
    db_path = tmp_path / "health.db"
    db_path.write_text("private-health-note " * 100)
    assert doctor.main(["--db-path", str(db_path)]) == 1
    out = capsys.readouterr().out
    assert "FAIL  Database could not be read" in out
    assert "private-health-note" not in out


def test_newer_schema_fails(tmp_path, capsys):
    db_path = _make_db(tmp_path, with_data=False)
    conn = sqlite3.connect(db_path)
    conn.execute(f"PRAGMA user_version = {doctor.SCHEMA_VERSION + 1}")
    conn.close()
    assert doctor.main(["--db-path", str(db_path)]) == 1
    assert "is newer than this release" in capsys.readouterr().out


def test_passphrase_value_is_never_printed(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HEALTH_DB_PASSPHRASE", "hunter2-secret")
    doctor.main(["--db-path", str(tmp_path / "h.db")])
    assert "hunter2-secret" not in capsys.readouterr().out


def test_print_config_is_json_with_absolute_paths(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(doctor, "find_server_command", lambda: "/x/quantified-self-mcp")
    assert doctor.main(["--print-config", "--db-path", str(tmp_path / "h.db")]) == 0
    entry = json.loads(capsys.readouterr().out)["mcpServers"]["quantified-self"]
    assert entry == {"command": "/x/quantified-self-mcp", "env": {"HEALTH_DB_PATH": str((tmp_path / "h.db").resolve())}}


def test_health_db_follows_health_db_path(tmp_path):
    # The server and importer honour HEALTH_DB_PATH; the doctor must look at the same file,
    # from any working directory, not at a relative ./data/health.db.
    target = tmp_path / "elsewhere" / "h.db"
    env = {**os.environ, "HEALTH_DB_PATH": str(target)}
    repo = Path(__file__).resolve().parent.parent
    out = subprocess.run(
        [sys.executable, "-c", "import doctor; print(doctor.HEALTH_DB)"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert Path(out) == target
