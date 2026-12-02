"""Tests for Health Auto Export JSON adapter (import_adapters.py::adapt_health_auto_export)."""

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from import_adapters import ADAPTERS, adapt_health_auto_export, detect_adapter
from init_db import init_health_db
from source_coverage import KNOWN_STATISTICS

REPO = Path(__file__).resolve().parent.parent


def test_health_auto_export_is_registered_and_hrv_is_sdnn(tmp_path):
    assert ADAPTERS["health-auto-export"] is adapt_health_auto_export
    assert KNOWN_STATISTICS[("health-auto-export", "hrv_ms")] == "sdnn"
    sample = tmp_path / "hae.json"
    sample.write_text("{}", encoding="utf-8")
    assert detect_adapter(sample) == "csv"


def test_health_auto_export_sample_fixture():
    res = adapt_health_auto_export(REPO / "sample_data" / "health_auto_export_sample.json")
    assert res.skipped == 0
    assert res.rows == [
        {
            "date": "2026-03-01",
            "steps": 8640,
            "sleep_hours": 7.25,
            "resting_heart_rate": 54,
            "workout_minutes": 40,
            "hrv_ms": 51.4,
        }
    ]
    assert all(r.source == "Apple Watch" for r in res.canonical_records)
    assert all(r.timezone == "-05:00" for r in res.canonical_records)


def test_health_auto_export_conversions_and_workout_dedup(tmp_path):
    payload = {
        "data": {
            "metrics": [
                {
                    "name": "weight_body_mass",
                    "units": "lb",
                    "data": [{"qty": 160.0, "date": "2026-03-02 07:00:00 -0500"}],
                },
                {
                    "name": "dietary_water",
                    "units": "L",
                    "data": [{"qty": 2.25, "date": "2026-03-02 18:00:00 -0500"}],
                },
                {
                    "name": "apple_exercise_time",
                    "units": "min",
                    "data": [
                        {"qty": 99, "date": "2026-03-02 20:00:00 -0500"},  # skipped because workout exists
                        {"qty": 25, "date": "2026-03-03 20:00:00 -0500"},  # kept as fallback
                    ],
                },
                {
                    "name": "blood_oxygen_saturation",
                    "units": "%",
                    "data": [{"qty": 98, "date": "2026-03-02 07:00:00 -0500"}],
                },
            ],
            "workouts": [
                {
                    "id": "w-1",
                    "name": "Cycling",
                    "start": "2026-03-02 17:00:00 -0500",
                    "duration": 1800,
                }
            ],
        }
    }
    p = tmp_path / "hae.json"
    p.write_text(json.dumps(payload), encoding="utf-8")

    res = adapt_health_auto_export(p)
    assert res.skipped == 0
    assert res.unsupported_types == {"blood_oxygen_saturation": 1}
    by_day = {r["date"]: r for r in res.rows}
    assert abs(by_day["2026-03-02"]["weight_kg"] - 72.57) < 0.02
    assert by_day["2026-03-02"]["water_ml"] == 2250
    assert by_day["2026-03-02"]["workout_minutes"] == 30  # from workout, not 99
    assert by_day["2026-03-03"]["workout_minutes"] == 25  # fallback apple_exercise_time


def test_health_auto_export_end_to_end_init_db(tmp_path):
    db_path = tmp_path / "health.db"
    init_health_db(
        REPO / "sample_data" / "health_auto_export_sample.json",
        db_path,
        replace=False,
        source="health-auto-export",
    )
    conn = sqlite3.connect(db_path)
    try:
        rows = dict(conn.execute("SELECT metric, value FROM daily_metrics WHERE date = '2026-03-01'").fetchall())
        assert rows["steps"] == 8640
        assert rows["sleep_hours"] == 7.25
        assert rows["workout_minutes"] == 40
    finally:
        conn.close()
