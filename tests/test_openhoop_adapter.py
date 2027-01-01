"""Tests for the OpenHoop day-export adapter (import_adapters.py::adapt_openhoop).

sample_data/openhoop_sample.json is the unedited output of OpenHoop's own CLI for its simulated band, so it holds
no real health data: `openhoop sim --days 9`, then `openhoop export --days`.
"""

import copy
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from import_adapters import ADAPTERS, RowError, adapt_openhoop
from init_db import init_health_db

REPO = Path(__file__).resolve().parent.parent
SAMPLE = REPO / "sample_data" / "openhoop_sample.json"

UNITS = {"steps": "steps", "time_asleep": "minutes", "resting_heart_rate": "bpm", "hrv": "ms", "load": "0 to 100"}


def _write(tmp_path, days, units=UNITS):
    path = tmp_path / "openhoop_days.json"
    metrics = {key: {"name": key, "unit": unit, "level": "B", "meaning": ""} for key, unit in units.items()}
    path.write_text(json.dumps({"app_version": "0.6.0", "metrics": metrics, "days": days}), encoding="utf-8")
    return path


def test_openhoop_is_registered():
    assert ADAPTERS["openhoop"] is adapt_openhoop


def test_openhoop_sample_maps_four_metrics_and_reports_the_rest():
    res = adapt_openhoop(SAMPLE)
    assert res.skipped == 0
    assert res.present_columns == ["steps", "sleep_hours", "resting_heart_rate", "hrv_ms"]
    assert len(res.rows) == 10
    # The first day was synced from the afternoon on: steps, but no night. The gaps stay gaps.
    assert res.rows[0] == {"date": "2026-12-23", "steps": 1382}
    # 441 minutes asleep.
    assert res.rows[1] == {
        "date": "2026-12-24",
        "steps": 8546,
        "sleep_hours": 7.35,
        "resting_heart_rate": 49,
        "hrv_ms": 54.0,
    }
    assert res.unsupported_types == {
        "readiness": 2,
        "sleep_score": 9,
        "load": 9,
        "time_in_bed": 9,
        "sleep_need": 9,
        "sleep_debt": 9,
        "respiratory_rate": 9,
        "blood_oxygen": 9,
        "skin_temperature": 9,
        "skin_temperature_change": 6,
    }


def test_openhoop_records_carry_their_provenance():
    records = {r.metric: r for r in adapt_openhoop(SAMPLE).canonical_records if r.timestamp[:10] == "2026-12-24"}
    hrv = records["hrv_ms"]
    assert (hrv.hrv_algorithm, hrv.source_field, hrv.unit) == ("rmssd", "hrv", "ms")
    assert hrv.source_record_id == "OpenHoop/hrv:2026-12-24"
    assert {r.source for r in records.values()} == {"OpenHoop"}
    assert {r.timestamp for r in records.values()} == {"2026-12-24T12:00:00"}


def test_openhoop_null_is_a_gap_and_zero_is_a_value(tmp_path):
    path = _write(
        tmp_path,
        [
            {"day": "2026-03-01", "steps": 0, "hrv": None, "reasons": {"hrv": "no-sleep"}, "flags": []},
            {"day": "2026-03-02", "steps": None, "hrv": None, "reasons": {}, "flags": []},
        ],
    )
    res = adapt_openhoop(path)
    assert res.rows == [{"date": "2026-03-01", "steps": 0}]
    assert res.skipped == 0


@pytest.mark.parametrize("unit", ["hours", None])
def test_openhoop_refuses_a_file_whose_unit_changed(tmp_path, unit):
    path = _write(tmp_path, [{"day": "2026-03-01", "time_asleep": 7.5}], {**UNITS, "time_asleep": unit})
    with pytest.raises(RowError, match="time_asleep must be in minutes"):
        adapt_openhoop(path)


def test_openhoop_bad_values_and_days_are_counted_not_fatal(tmp_path, capsys):
    path = _write(
        tmp_path,
        [
            {"day": "2026-03-01", "steps": "many", "resting_heart_rate": 900, "hrv": True, "time_asleep": 450},
            {"day": "2026-03-01", "steps": 5000, "time_asleep": 450},
            {"day": "2026-03-02", "steps": 10**400},
            {"day": "yesterday", "steps": 5000},
            {"day": "2026-02-30", "steps": 5000},
            "not a day",
        ],
    )
    res = adapt_openhoop(path)
    assert res.rows == [{"date": "2026-03-01", "sleep_hours": 7.5}]
    assert res.skipped == 8
    assert "listed more than once" in capsys.readouterr().err


@pytest.mark.parametrize("payload", [[], {"days": []}, {"metrics": {}, "days": {}}, {"data": []}])
def test_openhoop_rejects_other_json(tmp_path, payload):
    path = tmp_path / "other.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(RowError, match="not an OpenHoop day export"):
        adapt_openhoop(path)


def test_openhoop_end_to_end_reimport_updates_only_what_changed(tmp_path, capsys):
    db_path = tmp_path / "health.db"

    def measurements():
        conn = sqlite3.connect(db_path)
        try:
            return conn.execute("SELECT id, timestamp, metric, value FROM measurements ORDER BY id").fetchall()
        finally:
            conn.close()

    init_health_db(SAMPLE, db_path, replace=False, source="openhoop", report=True)
    assert "Unsupported: 10 record type(s)" in capsys.readouterr().out
    first = measurements()
    assert len(first) == 37

    init_health_db(SAMPLE, db_path, replace=False, source="openhoop")
    assert measurements() == first

    # The last day of an export is still running; a later export holds its full step count.
    later = copy.deepcopy(json.loads(SAMPLE.read_text(encoding="utf-8")))
    later["days"][-1]["steps"] += 1000
    path = tmp_path / "later.json"
    path.write_text(json.dumps(later), encoding="utf-8")
    init_health_db(path, db_path, replace=False, source="openhoop")
    conn = sqlite3.connect(db_path)
    try:
        steps = dict(conn.execute("SELECT date, value FROM daily_metrics WHERE metric = 'steps'").fetchall())
    finally:
        conn.close()
    assert steps["2027-01-01"] == 9260
    assert len(measurements()) == 37
