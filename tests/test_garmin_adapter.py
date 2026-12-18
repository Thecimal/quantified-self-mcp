"""Tests for Garmin Connect GDPR / export adapter (import_adapters.py::adapt_garmin)."""

import json
import sqlite3
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from import_adapters import ADAPTERS, adapt_garmin, detect_adapter
from init_db import init_health_db

REPO = Path(__file__).resolve().parent.parent


def test_garmin_is_registered(tmp_path):
    # Garmin HRV is not RMSSD wholesale: only its "rmssd" field states the statistic, so the algorithm is
    # recorded per field (see tests/test_hrv_algorithm_provenance.py).
    assert ADAPTERS["garmin"] is adapt_garmin
    sample = tmp_path / "garmin.json"
    sample.write_text("[]", encoding="utf-8")
    assert detect_adapter(sample) == "csv"


def test_garmin_sample_fixture_parses_cleanly():
    res = adapt_garmin(REPO / "sample_data" / "garmin_sample.json")
    assert res.skipped == 0
    assert set(res.present_columns) == {"steps", "sleep_hours", "resting_heart_rate", "workout_minutes", "heart_rate"}
    assert res.rows == [
        {
            "date": "2026-03-01",
            "steps": 9840,
            "sleep_hours": 7.5,
            "resting_heart_rate": 53,
            "workout_minutes": 35,
            "heart_rate": 152,
        }
    ]
    sources = {r.source for r in res.canonical_records}
    assert sources == {"Garmin", "Forerunner 265"}
    tzs = {r.timezone for r in res.canonical_records if r.timezone}
    assert tzs == {"+01:00"}


def test_garmin_gdpr_zip_and_activities_csv(tmp_path):
    zip_path = tmp_path / "garmin_export.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(
            "DI_CONNECT/DI-Connect-Aggregator/UDSFile_2026-03-01.json",
            json.dumps([{"calendarDate": "2026-03-02", "totalSteps": 11200, "restingHeartRate": 51}]),
        )
        zf.writestr(
            "DI_CONNECT/DI-Connect-Wellness/2026_sleepData.json",
            json.dumps(
                [
                    {
                        "calendarDate": "2026-03-02",
                        "deepSleepSeconds": 3600,
                        "lightSleepSeconds": 18000,
                        "remSleepSeconds": 3600,
                        "validation": "DEVICE",
                    },
                    {
                        "calendarDate": "2026-03-03",
                        "deepSleepSeconds": 3600,
                        "validation": "OFF_WRIST",
                    },
                ]
            ),
        )
        zf.writestr(
            "DI_CONNECT/DI-Connect-Metrics/biometrics.json",
            json.dumps([{"samplePk": 42, "calendarDate": "2026-03-02", "weight": 73200.0}]),
        )
        zf.writestr(
            "DI_CONNECT/DI-Connect-Wellness/wellnessActivities.json",
            json.dumps([{"calendarDate": "2026-03-02", "hrvValue": 62.3}]),
        )
        zf.writestr(
            "Activities.csv",
            "Activity Type,Date,Title,Time,Avg HR\nRunning,2026-03-02 07:30:00,Morning Run,00:45:00,148\n",
        )

    res = adapt_garmin(zip_path)
    assert res.skipped == 0
    assert res.rows == [
        {
            "date": "2026-03-02",
            "steps": 11200,
            "sleep_hours": 7.0,
            "resting_heart_rate": 51,
            "weight_kg": 73.2,
            "workout_minutes": 45,
            "heart_rate": 148,
            "hrv_ms": 62.3,
        }
    ]


def test_garmin_rejects_out_of_bounds_via_canonical_contract(tmp_path):
    p = tmp_path / "uds.json"
    p.write_text(
        json.dumps(
            [
                {"calendarDate": "2026-03-01", "totalSteps": 999999},
                {"calendarDate": "2026-03-02", "totalSteps": 7500},
            ]
        ),
        encoding="utf-8",
    )
    res = adapt_garmin(p)
    assert res.skipped == 1
    assert res.rows == [{"date": "2026-03-02", "steps": 7500}]


def test_garmin_end_to_end_init_db(tmp_path):
    db_path = tmp_path / "health.db"
    init_health_db(REPO / "sample_data" / "garmin_sample.json", db_path, replace=False, source="garmin")
    conn = sqlite3.connect(db_path)
    try:
        rows = dict(conn.execute("SELECT metric, value FROM daily_metrics WHERE date = '2026-03-01'").fetchall())
        assert rows["steps"] == 9840
        assert rows["sleep_hours"] == 7.5
        assert rows["workout_minutes"] == 35
    finally:
        conn.close()
