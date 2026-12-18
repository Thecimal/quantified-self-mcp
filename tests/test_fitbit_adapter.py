"""Tests for Fitbit Takeout / export adapter (import_adapters.py::adapt_fitbit)."""

import json
import sqlite3
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from import_adapters import ADAPTERS, adapt_fitbit, detect_adapter
from init_db import init_health_db

REPO = Path(__file__).resolve().parent.parent


def test_fitbit_is_registered(tmp_path):
    # HRV algorithm is recorded per field, not per importer: see tests/test_hrv_algorithm_provenance.py.
    assert ADAPTERS["fitbit"] is adapt_fitbit
    sample = tmp_path / "fitbit.json"
    sample.write_text("[]", encoding="utf-8")
    assert detect_adapter(sample) == "csv"


def test_fitbit_sample_fixture_parses_cleanly():
    res = adapt_fitbit(REPO / "sample_data" / "fitbit_sample.json")
    assert res.skipped == 0
    assert set(res.present_columns) == {"steps", "sleep_hours", "resting_heart_rate", "weight_kg", "workout_minutes"}
    assert res.rows == [
        {
            "date": "2026-03-01",
            "steps": 9350,
            "sleep_hours": 7.3,
            "resting_heart_rate": 55,
            "weight_kg": 72.4,
            "workout_minutes": 40,
        }
    ]
    assert all(r.source == "Fitbit" for r in res.canonical_records)
    ids = {r.source_record_id for r in res.canonical_records if r.source_record_id}
    assert ids == {"Fitbit/sleep:1001", "Fitbit/exercise:2001", "Fitbit/weight:3001"}


def test_fitbit_takeout_zip_with_json_and_csv_and_sentinel_rhr(tmp_path):
    zip_path = tmp_path / "takeout-fitbit.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(
            "Takeout/Fitbit/Global Export Data/steps-2026-03-01.json",
            json.dumps([{"dateTime": "03/01/26 09:00:00", "value": "3500"}]),
        )
        zf.writestr(
            "Takeout/Fitbit/Global Export Data/resting_heart_rate-2026-03-01.json",
            json.dumps(
                [
                    {"dateTime": "03/01/26 00:00:00", "value": {"date": None, "value": 0.0, "error": 0.0}},
                    {"dateTime": "03/02/26 00:00:00", "value": {"date": "03/02/26", "value": 54.6, "error": 0.5}},
                ]
            ),
        )
        zf.writestr(
            "Takeout/Fitbit/Global Export Data/heart_rate-2026-03-01.json",
            json.dumps([{"dateTime": "03/01/26 10:00:00", "value": {"bpm": 78, "confidence": 2}}]),
        )
        zf.writestr(
            "Takeout/Fitbit/Global Export Data/weight-2026-03-01.json",
            json.dumps([{"logId": 77, "date": "03/01/26", "time": "07:00:00", "weight": 154.32, "unit": "lb"}]),
        )
        zf.writestr(
            "Takeout/Fitbit/Heart Rate Variability/Daily Heart Rate Variability Summary - 2026-03-01.csv",
            "timestamp,rmssd,coverage\n2026-03-01T00:00:00,48.6,0.92\n",
        )

    res = adapt_fitbit(zip_path)
    assert res.skipped == 0
    by_day = {r["date"]: r for r in res.rows}
    assert by_day["2026-03-01"]["steps"] == 3500
    assert by_day["2026-03-01"]["heart_rate"] == 78
    assert by_day["2026-03-01"]["hrv_ms"] == 48.6
    assert abs(by_day["2026-03-01"]["weight_kg"] - 70.0) < 0.05
    assert "resting_heart_rate" not in by_day["2026-03-01"]  # sentinel zero ignored cleanly
    assert by_day["2026-03-02"]["resting_heart_rate"] == 55


def test_fitbit_rejects_out_of_bounds_via_canonical_contract(tmp_path):
    p = tmp_path / "steps-bad.json"
    p.write_text(
        json.dumps(
            [
                {"dateTime": "03/01/26 08:00:00", "value": "999999"},
                {"dateTime": "03/01/26 09:00:00", "value": "1200"},
            ]
        ),
        encoding="utf-8",
    )
    res = adapt_fitbit(p)
    assert res.skipped == 1
    assert res.rows == [{"date": "2026-03-01", "steps": 1200}]


def test_fitbit_end_to_end_init_db(tmp_path):
    db_path = tmp_path / "health.db"
    init_health_db(REPO / "sample_data" / "fitbit_sample.json", db_path, replace=False, source="fitbit")
    conn = sqlite3.connect(db_path)
    try:
        rows = dict(conn.execute("SELECT metric, value FROM daily_metrics WHERE date = '2026-03-01'").fetchall())
        assert rows["steps"] == 9350
        assert rows["sleep_hours"] == 7.3
        assert rows["resting_heart_rate"] == 55
        sources = [r[0] for r in conn.execute("SELECT DISTINCT source FROM measurements").fetchall()]
        assert sources == ["Fitbit"]
    finally:
        conn.close()


def _sleep_log(log_id, day, start, end, minutes, thirty_day_avg=0):
    """A Fitbit sleep log in the shape real exports use (field names from PMData's sleep.json)."""
    return {
        "logId": log_id,
        "dateOfSleep": day,
        "startTime": start,
        "endTime": end,
        "minutesAsleep": minutes,
        "type": "stages",
        "levels": {"summary": {"deep": {"minutes": 40, "thirtyDayAvgMinutes": thirty_day_avg}}},
    }


def _sleep_file(tmp_path, logs):
    path = tmp_path / "sleep.json"
    path.write_text(json.dumps(logs), encoding="utf-8")
    return path


def test_a_sleep_log_repeated_in_the_export_counts_once(tmp_path, capsys):
    # Real exports repeat some logs (same logId, in two monthly files), differing only in Fitbit's rolling
    # thirtyDayAvgMinutes. Counting both doubled the night: 12.2 h became 24.4 h in one real export.
    first = _sleep_log(9001, "2026-03-02", "2026-03-02 01:00:00", "2026-03-02T09:00:00.000", 420, 0)
    again = _sleep_log(9001, "2026-03-02", "2026-03-02 01:00:00", "2026-03-02T09:00:00.000", 420, 55)
    res = adapt_fitbit(_sleep_file(tmp_path, [first, again]))
    assert res.rows == [{"date": "2026-03-02", "sleep_hours": 7.0}]
    assert res.skipped == 0
    assert [r.source_record_id for r in res.canonical_records] == ["Fitbit/sleep:9001"]
    assert "repeats 1 sleep log(s); each was counted once" in capsys.readouterr().err


def test_a_sleep_log_id_with_different_measurements_keeps_both_and_warns(tmp_path, capsys):
    a = _sleep_log(9002, "2026-03-03", "2026-03-03 00:00:00", "2026-03-03T06:00:00.000", 300)
    b = _sleep_log(9002, "2026-03-03", "2026-03-03 00:00:00", "2026-03-03T07:00:00.000", 360)
    res = adapt_fitbit(_sleep_file(tmp_path, [a, b]))
    assert res.rows == [{"date": "2026-03-03", "sleep_hours": 11.0}]  # which version is right cannot be told
    assert [r.source_record_id for r in res.canonical_records] == [None, None]  # the id names neither
    assert "sleep log 9002 more than once with different content" in capsys.readouterr().err


def test_a_night_split_across_logs_adds_up_exactly(tmp_path):
    # Rounding each log to 0.01 h before adding lost up to 0.01 h per extra log: 3 x 20 min gave 0.99 h.
    logs = [
        _sleep_log(9100 + i, "2026-03-04", f"2026-03-04 0{i}:00:00", f"2026-03-04T0{i}:20:00.000", 20) for i in range(3)
    ]
    assert adapt_fitbit(_sleep_file(tmp_path, logs)).rows == [{"date": "2026-03-04", "sleep_hours": 1.0}]
