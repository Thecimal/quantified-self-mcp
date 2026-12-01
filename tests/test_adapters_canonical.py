"""
Canonical ingestion contract tests for WHOOP, Oura, Google Fit, and CSV imports.

Verifies that every mapped observation passes through ingest.normalize_batch before
aggregation or storage, populates AdaptedImport.canonical_records (for adapters),
and never leaks validator-rejected records into daily rows or raw measurements.
"""

import dataclasses
import json
import sqlite3
import sys
import zipfile
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import import_adapters  # noqa: E402
import init_db  # noqa: E402
from import_adapters import adapt_google_fit, adapt_oura, adapt_whoop  # noqa: E402
from ingest import CanonicalRecord, NormalizedBatch  # noqa: E402
from ingest import normalize_batch as real_normalize_batch  # noqa: E402
from init_db import _load_csv_rows, init_health_db  # noqa: E402


def _spy_adapters(monkeypatch):
    seen = []

    def spy(raws):
        raws = list(raws)
        seen.extend(raws)
        return real_normalize_batch(raws)

    monkeypatch.setattr(import_adapters, "normalize_batch", spy)
    return seen


def _reject_all_adapters(monkeypatch):
    def reject_everything(raws):
        return NormalizedBatch([], [(i, "rejected for test") for i, _ in enumerate(raws)])

    monkeypatch.setattr(import_adapters, "normalize_batch", reject_everything)


# ---- WHOOP canonical contract ---------------------------------------------------------------------------------


def test_whoop_routes_all_metrics_through_canonical_validator(monkeypatch):
    seen = _spy_adapters(monkeypatch)
    adapted = adapt_whoop(REPO / "sample_data" / "whoop_sample.json")

    assert {r["metric"] for r in seen} == {"sleep_hours", "workout_minutes", "resting_heart_rate", "hrv_ms"}
    assert len(adapted.canonical_records) == len(adapted.raw_measurements) == 11
    assert all(isinstance(r, CanonicalRecord) for r in adapted.canonical_records)
    assert {r.source for r in adapted.canonical_records} == {"WHOOP"}
    assert {r.unit for r in adapted.canonical_records} == {"h", "min", "bpm", "ms"}
    assert all(r.source_record_id and r.source_record_id.startswith("WHOOP/") for r in adapted.canonical_records)
    assert all(r.timezone is not None for r in adapted.canonical_records)


def test_whoop_utc_offset_zero_becomes_utc_on_canonical_record(tmp_path):
    payload = [
        {
            "id": "s-utc",
            "start": "2026-03-02T00:00:00.000Z",
            "end": "2026-03-02T07:00:00.000Z",
            "timezone_offset": "+00:00",
            "nap": False,
            "score_state": "SCORED",
            "score": {
                "stage_summary": {
                    "total_light_sleep_time_milli": 14_400_000,
                    "total_slow_wave_sleep_time_milli": 5_400_000,
                    "total_rem_sleep_time_milli": 5_400_000,
                }
            },
        }
    ]
    path = tmp_path / "whoop_utc.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    (rec,) = adapt_whoop(path).canonical_records
    assert rec.timezone == "UTC"
    assert rec.timestamp == "2026-03-02T07:00:00"


def test_whoop_validator_rejection_drops_everything_and_recovery_is_atomic(tmp_path, monkeypatch):
    _reject_all_adapters(monkeypatch)
    adapted = adapt_whoop(REPO / "sample_data" / "whoop_sample.json")
    assert adapted.rows == []
    assert adapted.raw_measurements == []
    assert adapted.canonical_records == []
    assert adapted.present_columns == []
    assert adapted.skipped > 0

    def reject_hrv(raws):
        raws = list(raws)
        kept = []
        rejected = []
        for i, r in enumerate(raws):
            if r["metric"] == "hrv_ms":
                rejected.append((i, "hrv rejected"))
            else:
                kept.extend(real_normalize_batch([r]).records)
        return NormalizedBatch(kept, rejected)

    monkeypatch.setattr(import_adapters, "normalize_batch", reject_hrv)
    adapted2 = adapt_whoop(REPO / "sample_data" / "whoop_sample.json")
    assert {r.metric for r in adapted2.canonical_records} == {"sleep_hours", "workout_minutes"}
    assert all("resting_heart_rate" not in row for row in adapted2.rows)


# ---- Oura canonical contract ----------------------------------------------------------------------------------


def test_oura_routes_all_metrics_through_canonical_validator(tmp_path, monkeypatch):
    seen = _spy_adapters(monkeypatch)
    payload = [
        {
            "id": "sleep-1",
            "day": "2026-03-01",
            "total_sleep_duration": 27_000,
            "average_hrv": 55.2,
            "lowest_heart_rate": 51,
        },
        {"id": "act-1", "day": "2026-03-01", "steps": 9200},
        {"id": "work-1", "day": "2026-03-01", "activity": "run", "duration": 1800},
    ]
    path = tmp_path / "oura.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    adapted = adapt_oura(path)
    assert {r["metric"] for r in seen} == {"sleep_hours", "hrv_ms", "resting_heart_rate", "steps", "workout_minutes"}
    assert len(adapted.canonical_records) == 5
    assert {r.unit for r in adapted.canonical_records} == {"h", "ms", "bpm", "count", "min"}
    assert all(r.source == "Oura" for r in adapted.canonical_records)
    assert {r.source_record_id for r in adapted.canonical_records} == {
        "Oura/sleep_hours:sleep-1",
        "Oura/hrv_ms:sleep-1",
        "Oura/resting_heart_rate:sleep-1",
        "Oura/steps:act-1",
        "Oura/workout_minutes:work-1",
    }


def test_oura_validator_rejection_and_transformation_apply(tmp_path, monkeypatch):
    payload = [{"day": "2026-03-01", "steps": 4000}, {"day": "2026-03-02", "steps": 300_000}]
    path = tmp_path / "oura.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    adapted = adapt_oura(path)
    assert adapted.rows == [{"date": "2026-03-01", "steps": 4000}]
    assert adapted.skipped == 1
    assert len(adapted.canonical_records) == 1

    def double_steps(raws):
        batch = real_normalize_batch(raws)
        doubled = [dataclasses.replace(r, value=r.value * 2) if r.metric == "steps" else r for r in batch.records]
        return NormalizedBatch(doubled, batch.rejected)

    monkeypatch.setattr(import_adapters, "normalize_batch", double_steps)
    adapted2 = adapt_oura(path)
    assert adapted2.rows == [{"date": "2026-03-01", "steps": 8000}]
    assert [m["value"] for m in adapted2.raw_measurements] == [8000.0]

    _reject_all_adapters(monkeypatch)
    adapted3 = adapt_oura(path)
    assert adapted3.rows == [] and adapted3.canonical_records == [] and adapted3.raw_measurements == []


# ---- Google Fit canonical contract ----------------------------------------------------------------------------


def _ns(iso_utc: str) -> str:
    return str(int(datetime.fromisoformat(iso_utc.replace("Z", "+00:00")).timestamp() * 1_000_000_000))


def test_google_fit_routes_all_sources_through_canonical_validator(tmp_path, monkeypatch):
    seen = _spy_adapters(monkeypatch)
    t1 = "2026-03-10T10:00:00Z"
    t2 = "2026-03-10T10:30:00Z"
    local_day = datetime.fromisoformat(t1.replace("Z", "+00:00")).astimezone().date().isoformat()

    zip_path = tmp_path / "takeout.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(
            "Takeout/Fit/All Data/points.json",
            json.dumps(
                {
                    "Data Points": [
                        {
                            "startTimeNanos": _ns(t1),
                            "endTimeNanos": _ns(t2),
                            "dataTypeName": "com.google.step_count.delta",
                            "value": [{"intVal": 3500}],
                        },
                        {
                            "startTimeNanos": _ns(t1),
                            "endTimeNanos": _ns(t2),
                            "dataTypeName": "com.google.hydration",
                            "value": [{"fpVal": 0.4}],
                        },
                    ]
                }
            ),
        )
        zf.writestr(
            "Takeout/Fit/All Sessions/run.json",
            json.dumps({"fitnessActivity": "running", "startTime": t1, "endTime": t2}),
        )
        zf.writestr(
            "Takeout/Fit/Daily activity metrics/Daily activity metrics.csv",
            f"Date,Step count,Move Minutes count\n{local_day},3500,30\n2026-03-11,5000,25\n",
        )

    adapted = adapt_google_fit(zip_path)
    assert {r["metric"] for r in seen} == {"steps", "water_ml", "workout_minutes"}
    assert all(r.source == "Google Fit" for r in adapted.canonical_records)
    # Local day timestamps must be naive (no offset or trailing Z)
    assert all("+" not in r.timestamp and not r.timestamp.endswith("Z") for r in adapted.canonical_records)
    # Covered local_day CSV steps & move minutes are NOT duplicated onto canonical_records
    assert [(r.timestamp[:10], r.metric, r.value) for r in adapted.canonical_records].count(
        (local_day, "steps", 3500.0)
    ) == 1
    assert any(r.timestamp == "2026-03-11T12:00:00" and r.metric == "steps" for r in adapted.canonical_records)


def test_google_fit_validator_rejection_allows_csv_fallback_or_drops_all(tmp_path, monkeypatch):
    t1 = "2026-03-10T10:00:00Z"
    local_day = datetime.fromisoformat(t1.replace("Z", "+00:00")).astimezone().date().isoformat()
    zip_path = tmp_path / "takeout.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(
            "Takeout/Fit/All Data/points.json",
            json.dumps(
                {
                    "Data Points": [
                        {
                            "startTimeNanos": _ns(t1),
                            "endTimeNanos": _ns(t1),
                            "dataTypeName": "com.google.step_count.delta",
                            "value": [{"intVal": 500_000}],  # out of bounds
                        }
                    ]
                }
            ),
        )
        zf.writestr(
            "Takeout/Fit/Daily activity metrics/Daily activity metrics.csv",
            f"Date,Step count\n{local_day},4200\n",
        )

    adapted = adapt_google_fit(zip_path)
    assert adapted.skipped == 1
    assert adapted.rows == [{"date": local_day, "steps": 4200}]

    _reject_all_adapters(monkeypatch)
    adapted_none = adapt_google_fit(zip_path)
    assert adapted_none.rows == [] and adapted_none.canonical_records == [] and adapted_none.raw_measurements == []


# ---- CSV canonical contract -----------------------------------------------------------------------------------


def test_csv_loader_routes_observations_through_canonical_validator(tmp_path, monkeypatch):
    seen = []

    def spy(raws):
        raws = list(raws)
        seen.extend(raws)
        return real_normalize_batch(raws)

    monkeypatch.setattr(init_db, "normalize_batch", spy)
    csv_path = tmp_path / "health.csv"
    csv_path.write_text(
        "date,steps,sleep_hours,mood\n"
        "2026-03-01,8000,7.5,4\n"
        "2026-03-02,250000,7.5,4\n"  # steps out of bounds -> whole row skipped
        "2026-03-03,,8.0,\n",
        encoding="utf-8",
    )

    rows, cols, skipped = _load_csv_rows(csv_path)
    assert {r["metric"] for r in seen} == {"steps", "sleep_hours", "mood"}
    assert skipped == 1
    assert cols == ["steps", "sleep_hours", "mood"]
    assert rows == [
        {"date": "2026-03-01", "steps": 8000, "sleep_hours": 7.5, "mood": 4},
        {"date": "2026-03-03", "steps": None, "sleep_hours": 8.0, "mood": None},
    ]


def test_csv_validator_rejection_and_transformation_flow_into_db(tmp_path, monkeypatch):
    csv_path = tmp_path / "health.csv"
    csv_path.write_text("date,steps,sleep_hours\n2026-03-01,3000,7.0\n", encoding="utf-8")

    def double_steps(raws):
        batch = real_normalize_batch(raws)
        doubled = [dataclasses.replace(r, value=r.value * 2) if r.metric == "steps" else r for r in batch.records]
        return NormalizedBatch(doubled, batch.rejected)

    monkeypatch.setattr(init_db, "normalize_batch", double_steps)
    db_path = tmp_path / "health.db"
    init_health_db(csv_path, db_path, replace=False)

    conn = sqlite3.connect(db_path)
    daily = dict(conn.execute("SELECT metric, value FROM daily_metrics WHERE date = '2026-03-01'").fetchall())
    conn.close()
    assert daily == {"steps": 6000.0, "sleep_hours": 7.0}

    def reject_all(raws):
        return NormalizedBatch([], [(i, "rejected") for i, _ in enumerate(raws)])

    monkeypatch.setattr(init_db, "normalize_batch", reject_all)
    rows, _, skipped = _load_csv_rows(csv_path)
    assert rows == []
    assert skipped == 1
