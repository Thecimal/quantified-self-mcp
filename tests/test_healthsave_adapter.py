"""Tests for the HealthSave CSV/JSON adapter (import_adapters.py::adapt_healthsave)."""

import csv
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from import_adapters import ADAPTERS, RowError, adapt_healthsave
from init_db import init_health_db
from source_coverage import KNOWN_STATISTICS

REPO = Path(__file__).resolve().parent.parent
SAMPLE = REPO / "sample_data" / "healthsave_sample.csv"
HEADER = "Date,Metric,Value,Unit,Source\n"

EXPECTED_ROWS = [
    {
        "date": "2026-03-01",
        "steps": 8640,
        "sleep_hours": 7.25,
        "resting_heart_rate": 54,
        "heart_rate": 66,
        "workout_minutes": 40,
        "hrv_ms": 51.4,
        "weight_kg": 72.5,
        "water_ml": 2250,
    },
    {"date": "2026-03-02", "steps": 9120, "workout_minutes": 25},
]


def test_healthsave_is_registered_and_hrv_is_sdnn():
    assert ADAPTERS["healthsave"] is adapt_healthsave
    assert KNOWN_STATISTICS[("healthsave", "hrv_ms")] == "sdnn"


def test_healthsave_csv_sample_keeps_day_totals_and_prefers_workouts():
    res = adapt_healthsave(SAMPLE)
    assert res.skipped == 0
    assert res.rows == EXPECTED_ROWS
    assert res.unsupported_types == {"workout_calories": 1, "sleep_core": 1}
    assert all(r.timezone == "-05:00" for r in res.canonical_records)
    workouts = [r for r in res.canonical_records if r.metric == "workout_minutes"]
    assert [(r.timestamp, r.source) for r in workouts] == [
        ("2026-03-01T18:00:00", "Apple Watch"),
        ("2026-03-02T00:00:00", "Total (deduplicated)"),
    ]


def test_healthsave_json_export_matches_csv(tmp_path):
    with SAMPLE.open(encoding="utf-8") as fh:
        rows = [
            {
                "date": r["Date"],
                "metric": r["Metric"],
                "value": float(r["Value"]),
                "unit": r["Unit"],
                "source": r["Source"],
            }
            for r in csv.DictReader(fh)
        ]
    p = tmp_path / "healthsave_export.json"
    p.write_text(json.dumps(rows, indent=2, sort_keys=True), encoding="utf-8")
    assert adapt_healthsave(p).rows == EXPECTED_ROWS


def test_healthsave_utc_dates_and_single_source_day_totals(tmp_path):
    p = tmp_path / "healthsave_export.csv"
    p.write_text(
        HEADER
        + "2026-03-05T00:00:00Z,step_count,4000.0,count,iPhone\n"
        + "2026-03-05T00:00:00Z,step_count,1500.0,count,Example Ring\n"
        + "2026-03-05T08:00:00Z,body_mass,160.0,lb,Smart Scale\n",
        encoding="utf-8",
    )
    res = adapt_healthsave(p)
    assert res.rows[0]["steps"] == 5500
    assert abs(res.rows[0]["weight_kg"] - 72.57) < 0.02
    assert {r.timezone for r in res.canonical_records} == {"UTC"}


def test_healthsave_bad_rows_are_counted_not_fatal(tmp_path, capsys):
    p = tmp_path / "healthsave_export.csv"
    p.write_text(
        HEADER
        + "2026-03-05T07:00:00+01:00,resting_heart_rate,not-a-number,count/min,Apple Watch\n"
        + "2026-03-05T07:00:00+01:00,resting_heart_rate,900.0,count/min,Apple Watch\n"
        + "2026-03-05T08:00:00+01:00,resting_heart_rate,58.0,count/min,Apple Watch\n",
        encoding="utf-8",
    )
    res = adapt_healthsave(p)
    assert res.skipped == 2
    assert res.rows == [{"date": "2026-03-05", "resting_heart_rate": 58}]
    assert "Skipping" in capsys.readouterr().err


def test_healthsave_rejects_other_csv_layouts(tmp_path):
    p = tmp_path / "other.csv"
    p.write_text("date,steps\n2026-03-01,8000\n", encoding="utf-8")
    with pytest.raises(RowError, match="not a HealthSave CSV"):
        adapt_healthsave(p)


def test_healthsave_end_to_end_init_db(tmp_path):
    db_path = tmp_path / "health.db"
    init_health_db(SAMPLE, db_path, replace=False, source="healthsave")
    conn = sqlite3.connect(db_path)
    try:
        rows = dict(conn.execute("SELECT metric, value FROM daily_metrics WHERE date = '2026-03-01'").fetchall())
        assert rows["steps"] == 8640
        assert rows["sleep_hours"] == 7.25
        assert rows["workout_minutes"] == 40
        assert rows["water_ml"] == 2250
    finally:
        conn.close()
