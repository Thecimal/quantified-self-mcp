"""Adversarial import inputs: decompression bombs, non-object records, and what a failed import records.

Each test feeds the real adapter (or the real importer) a hostile file and checks that it is refused or skipped
cleanly, and that nothing already stored is touched.
"""

from __future__ import annotations

import json
import sys
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import import_adapters  # noqa: E402
import init_db  # noqa: E402
import logic  # noqa: E402
from import_adapters import ADAPTERS  # noqa: E402


def _zip(path: Path, name: str, payload: bytes) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, payload)
    return path


@pytest.mark.parametrize(
    ("adapter", "member"),
    [("health-connect", "records.json"), ("google-fit", "data.csv"), ("google-fit", "data.json")],
)
def test_oversized_archive_member_is_refused_before_it_is_read(tmp_path, monkeypatch, adapter, member):
    monkeypatch.setattr(import_adapters, "MAX_ARCHIVE_MEMBER_BYTES", 1000)
    archive = _zip(tmp_path / "bomb.zip", member, b" " * 5000)
    with pytest.raises(SystemExit) as exc:
        ADAPTERS[adapter](archive)
    assert "limit" in str(exc.value)


def test_highly_compressible_member_is_refused_as_a_possible_bomb(tmp_path, monkeypatch):
    monkeypatch.setattr(import_adapters, "MIN_RATIO_CHECK_BYTES", 1000)
    archive = _zip(tmp_path / "bomb.zip", "apple_health_export/export.xml", b"<HealthData>" + b" " * 400_000)
    with pytest.raises(SystemExit) as exc:
        ADAPTERS["apple-health"](archive)
    assert "decompression bomb" in str(exc.value)


def test_an_ordinary_zipped_export_is_still_read(tmp_path):
    payload = json.dumps([{"recordType": "BloodPressureRecord"}]).encode()
    adapted = ADAPTERS["health-connect"](_zip(tmp_path / "ok.zip", "records.json", payload))
    assert adapted.unsupported_types == {"BloodPressureRecord": 1}


def test_health_connect_skips_records_that_are_not_objects(tmp_path):
    source = tmp_path / "records.json"
    source.write_text(json.dumps([None, 5, "text", [1], {"recordType": "BloodPressureRecord"}]))
    adapted = ADAPTERS["health-connect"](source)
    assert adapted.skipped == 4
    assert adapted.unsupported_types == {"BloodPressureRecord": 1}


@pytest.mark.parametrize("payload", [b"not json", b"\xff\xfe\x00bad", b"[" * 100_000])
def test_malformed_health_connect_input_leaves_existing_data_untouched(tmp_path, payload):
    db = tmp_path / "health.db"
    init_db.init_health_db(Path(__file__).resolve().parent.parent / "sample_data" / "health_sample.csv", db, False)
    with closing(logic.connect_writable(db)) as conn:
        before = conn.execute("SELECT COUNT(*), COALESCE(SUM(value), 0) FROM measurements").fetchone()
    bad = tmp_path / "bad.json"
    bad.write_bytes(payload)
    with pytest.raises((SystemExit, RecursionError)):
        init_db.init_health_db(bad, db, False, source="health-connect")
    with closing(logic.connect_writable(db)) as conn:
        assert conn.execute("SELECT COUNT(*), COALESCE(SUM(value), 0) FROM measurements").fetchone() == before


def test_load_stage_failure_records_the_exception_class_only(tmp_path, monkeypatch):
    """imports.error is returned to the model by get_import_status, so it must not quote the failure's message."""
    db = tmp_path / "health.db"
    csv_file = tmp_path / "labs_of_jane_doe.csv"
    csv_file.write_text("date,steps\n2026-01-01,100\n")

    def boom(*_args, **_kwargs):
        raise RuntimeError("insert failed for /home/jane/secret/blood_pressure.csv value=142.5")

    monkeypatch.setattr(init_db, "import_measurements", boom)
    with pytest.raises(RuntimeError):
        init_db.init_health_db(csv_file, db, False, source="csv")
    with closing(logic.connect_writable(db)) as conn:
        (error,) = conn.execute("SELECT error FROM imports ORDER BY id DESC LIMIT 1").fetchone()
    assert error.startswith("RuntimeError")
    assert "jane" not in error and "142.5" not in error and "/home" not in error


def test_interrupt_during_the_database_phase_rolls_the_whole_import_back(tmp_path, monkeypatch):
    """SEC-001: a KeyboardInterrupt after the purge must not commit the purge (or a partial insert)."""
    db = tmp_path / "health.db"
    with closing(logic.connect_writable(db)) as conn:
        logic.ensure_schema(conn)
        rows = [
            {"timestamp": f"2026-01-{d:02d}T08:00:00", "metric": "steps", "value": 100.0, "source": "x"}
            for d in range(1, 6)
        ]
        logic.import_measurements(conn, "imp", rows)
        before = conn.execute("SELECT COUNT(*) FROM measurements").fetchone()[0]

        def interrupt(_conn):
            raise KeyboardInterrupt

        monkeypatch.setattr(logic.db_invariant, "repair", lambda c: {"status": "ok", "issues": []})
        changed = [{**r, "value": 200.0} for r in rows]
        real_bulk = logic.db_invariant.bulk_insert_measurements

        def bulk(c, to_insert, before_insert=None):
            def purge_then_interrupt(cc):
                before_insert(cc)
                interrupt(cc)

            return real_bulk(c, to_insert, before_insert=purge_then_interrupt)

        monkeypatch.setattr(logic.db_invariant, "bulk_insert_measurements", bulk)
        with pytest.raises(KeyboardInterrupt):
            logic.import_measurements(conn, "imp", changed)
        monkeypatch.undo()
        assert conn.execute("SELECT COUNT(*) FROM measurements").fetchone()[0] == before
        assert conn.execute("SELECT DISTINCT value FROM measurements").fetchall() == [(100.0,)]
