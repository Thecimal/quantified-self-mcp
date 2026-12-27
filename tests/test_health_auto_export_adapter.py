"""Tests for Health Auto Export JSON adapter (import_adapters.py::adapt_health_auto_export)."""

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from import_adapters import ADAPTERS, adapt_health_auto_export, detect_adapter
from init_db import init_health_db

REPO = Path(__file__).resolve().parent.parent


def test_health_auto_export_is_registered(tmp_path):
    # HRV algorithm is recorded per field, not per importer: see tests/test_hrv_algorithm_provenance.py.
    assert ADAPTERS["health-auto-export"] is adapt_health_auto_export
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


def test_health_auto_export_heart_rate_is_persisted_with_provenance(tmp_path):
    # Closes the documented compatibility gap: adapt_health_auto_export and importing.md both claim
    # `heart_rate` support, but until now no test asserted an actual imported heart_rate value. See
    # docs/compatibility.md's Evidence section.
    payload = {
        "data": {
            "metrics": [
                {
                    "name": "heart_rate",
                    "units": "count/min",
                    "data": [
                        {"qty": 88, "date": "2026-04-05 09:00:00 -0400", "source": "Apple Watch"},
                        {"qty": 102, "date": "2026-04-05 15:00:00 -0400", "source": "Apple Watch"},
                    ],
                }
            ]
        }
    }
    p = tmp_path / "hae_heart_rate.json"
    p.write_text(json.dumps(payload), encoding="utf-8")

    res = adapt_health_auto_export(p)
    assert res.skipped == 0
    assert res.rows == [{"date": "2026-04-05", "heart_rate": 95}]  # mean of 88 and 102, rounded

    hr_records = [r for r in res.canonical_records if r.metric == "heart_rate"]
    assert len(hr_records) == 2
    assert {r.value for r in hr_records} == {88, 102}
    assert all(r.unit == "bpm" for r in hr_records)
    assert all(r.timestamp.startswith("2026-04-05") for r in hr_records)
    assert all(r.source == "Apple Watch" for r in hr_records)

    db_path = tmp_path / "health.db"
    init_health_db(p, db_path, replace=False, source="health-auto-export")
    conn = sqlite3.connect(db_path)
    try:
        measurement_rows = conn.execute(
            "SELECT value, unit, source, timestamp FROM measurements WHERE metric = 'heart_rate' ORDER BY timestamp"
        ).fetchall()
        assert measurement_rows == [
            (88, "bpm", "Apple Watch", "2026-04-05T09:00:00"),
            (102, "bpm", "Apple Watch", "2026-04-05T15:00:00"),
        ]

        daily = conn.execute(
            "SELECT value, resolved_source FROM daily_metrics WHERE metric = 'heart_rate' AND date = '2026-04-05'"
        ).fetchone()
        assert daily == (95, "Apple Watch")
    finally:
        conn.close()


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
