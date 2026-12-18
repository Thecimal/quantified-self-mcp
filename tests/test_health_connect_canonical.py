"""
Health Connect imports go through the canonical ingestion contract (ingest.py).

Every record is mapped to canonical observations and validated by ingest.normalize_batch before anything is
aggregated or stored. The daily aggregates and the stored per-origin totals are computed from the observations the
contract accepted, so the validator is the only way in. Source (metadata.dataOrigin), the original UTC offset and
a source_record_id built from metadata.id survive on AdaptedImport.canonical_records; the measurements table has no
column for the last two, so no schema changed and the stored rows are exactly what they were.
"""

import dataclasses
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import import_adapters  # noqa: E402
from import_adapters import adapt_health_connect  # noqa: E402
from ingest import CanonicalRecord, NormalizedBatch  # noqa: E402
from ingest import normalize_batch as real_normalize_batch
from init_db import init_health_db  # noqa: E402

WALKER = "com.example.walker"
TRACKER = "com.example.tracker"


def _export(tmp_path, records, name="hc.json"):
    path = tmp_path / name
    path.write_text(json.dumps({"records": records}), encoding="utf-8")
    return path


def _meta(origin=None, record_id=None):
    metadata = {}
    if record_id is not None:
        metadata["id"] = record_id
    if origin is not None:
        metadata["dataOrigin"] = {"packageName": origin}
    return {"metadata": metadata} if metadata else {}


def _steps(start="2026-06-01T08:00:00Z", count=1000, origin=None, record_id=None, **extra):
    return {
        "recordType": "StepsRecord",
        "startTime": start,
        "endTime": start,
        "count": count,
        **_meta(origin, record_id),
        **extra,
    }


def _weight(time="2026-06-01T08:00:00Z", value=70, unit="kilograms", **extra):
    return {"recordType": "WeightRecord", "time": time, "weight": {"value": value, "unit": unit}, **extra}


def _heart_rate(*bpm, start="2026-06-01T08:00:00Z", **extra):
    return {
        "recordType": "HeartRateRecord",
        "startTime": start,
        "endTime": start,
        "samples": [{"time": f"2026-06-01T08:{i:02d}:00Z", "beatsPerMinute": value} for i, value in enumerate(bpm)],
        **extra,
    }


def _sleep(start, end, stages=None, **extra):
    record = {"recordType": "SleepSessionRecord", "startTime": start, "endTime": end, **extra}
    if stages:
        record["stages"] = [{"stage": stage, "startTime": s, "endTime": e} for stage, s, e in stages]
    return record


# One of every record type this adapter supports (the sleep session once with stages, once without).
EVERY_TYPE = [
    _steps(count=1000, origin=WALKER, record_id="s1"),
    _steps("2026-06-01T09:00:00Z", 500, origin=WALKER, record_id="s2"),
    _heart_rate(60, 80, **_meta(WALKER, "h1")),
    {"recordType": "RestingHeartRateRecord", "time": "2026-06-01T06:00:00Z", "beatsPerMinute": 55},
    {"recordType": "HeartRateVariabilityRmssdRecord", "time": "2026-06-01T06:00:00Z", "heartRateVariabilityMillis": 40},
    {"recordType": "HeartRateVariabilityRecord", "time": "2026-06-01T06:30:00Z", "heartRateVariabilityRmssd": 50},
    _weight("2026-06-01T08:00:00Z", 150, "pounds"),
    _weight("2026-06-01T20:00:00Z", 68, "kilograms"),
    {
        "recordType": "ExerciseSessionRecord",
        "startTime": "2026-06-01T07:00:00Z",
        "endTime": "2026-06-01T07:30:00Z",
        **_meta(TRACKER),
    },
    {
        "recordType": "ExerciseSessionRecord",
        "startTime": "2026-06-01T18:00:00Z",
        "endTime": "2026-06-01T18:45:00Z",
        **_meta(TRACKER),
    },
    _sleep(
        "2026-06-01T22:00:00Z",
        "2026-06-02T06:00:00Z",
        [
            ("STAGE_TYPE_AWAKE", "2026-06-01T22:00:00Z", "2026-06-01T22:15:00Z"),
            ("STAGE_TYPE_DEEP", "2026-06-01T22:15:00Z", "2026-06-02T05:00:00Z"),
        ],
        **_meta(TRACKER),
    ),
    _sleep("2026-06-03T23:00:00Z", "2026-06-04T01:00:00Z"),
    {"recordType": "BloodPressureRecord", "time": "2026-06-01T08:00:00Z"},
]
METRICS_COVERED = {
    "steps",
    "heart_rate",
    "resting_heart_rate",
    "hrv_ms",
    "weight_kg",
    "workout_minutes",
    "sleep_hours",
}
SUPPORTED_RECORDS = len(EVERY_TYPE) - 1  # all but the BloodPressureRecord


def _spy_on_validator(monkeypatch):
    seen = []

    def spy(raws):
        raws = list(raws)
        seen.extend(raws)
        return real_normalize_batch(raws)

    monkeypatch.setattr(import_adapters, "normalize_batch", spy)
    return seen


# ---- the contract is the boundary -----------------------------------------------------------------------------


def test_every_supported_record_type_reaches_the_canonical_validator(tmp_path, monkeypatch):
    seen = _spy_on_validator(monkeypatch)
    adapted = adapt_health_connect(_export(tmp_path, EVERY_TYPE))

    assert {raw["metric"] for raw in seen} == METRICS_COVERED
    # 2 steps + 2 heart-rate samples + 1 resting + 2 HRV + 2 weight + 2 exercise + 1 asleep stage + 1 whole session
    assert len(seen) == 13
    assert all(set(raw) <= set(CanonicalRecord.__dataclass_fields__) for raw in seen)
    assert [r.metric for r in adapted.canonical_records] == [raw["metric"] for raw in seen]  # all valid: all kept
    assert adapted.skipped == 0
    assert adapted.unsupported_types == {"BloodPressureRecord": 1}


def test_what_the_validator_rejects_is_never_aggregated_or_stored(tmp_path, monkeypatch):
    # Fails if the adapter ever bypasses ingest.normalize_batch: a bypass would still aggregate every record.
    def reject_everything(raws):
        return NormalizedBatch([], [(index, "rejected for the test") for index, _ in enumerate(raws)])

    monkeypatch.setattr(import_adapters, "normalize_batch", reject_everything)
    adapted = adapt_health_connect(_export(tmp_path, EVERY_TYPE))

    assert adapted.rows == [] and adapted.raw_measurements == [] and adapted.canonical_records == []
    assert adapted.present_columns == []
    assert adapted.skipped == SUPPORTED_RECORDS  # a record is counted once, however many observations it had


def test_aggregates_are_computed_from_the_validated_records_not_the_raw_input(tmp_path, monkeypatch):
    def double_steps(raws):
        batch = real_normalize_batch(raws)
        doubled = [dataclasses.replace(r, value=r.value * 2) if r.metric == "steps" else r for r in batch.records]
        return NormalizedBatch(doubled, batch.rejected)

    monkeypatch.setattr(import_adapters, "normalize_batch", double_steps)
    adapted = adapt_health_connect(_export(tmp_path, [_steps(count=1000), _steps("2026-06-01T09:00:00Z", 500)]))

    assert adapted.rows == [{"date": "2026-06-01", "steps": 3000}]
    assert adapted.raw_measurements[0]["value"] == 3000


def test_invalid_values_and_units_are_rejected_without_aborting_the_rest(tmp_path, capsys):
    records = [
        _steps("2026-06-01T08:00:00Z", -5),  # below the metric's lower bound
        _steps("2026-06-02T08:00:00Z", 250000),  # above its upper bound
        _weight("2026-06-03T08:00:00Z", 11, "st"),  # a unit with no conversion
        _heart_rate(300, 80, start="2026-06-04T08:00:00Z"),  # one sample out of bounds, one fine
        _steps("2026-06-05T08:00:00Z", 1234),
        _weight("2026-06-05T09:00:00Z", 70.5),
        {"recordType": "RestingHeartRateRecord", "time": "2026-06-05T06:00:00Z", "beatsPerMinute": 10},
    ]
    for record in records[3:4]:  # the samples above carry June 1st dates; give them the record's day
        for sample in record["samples"]:
            sample["time"] = "2026-06-04" + sample["time"][10:]
    adapted = adapt_health_connect(_export(tmp_path, records))
    err = capsys.readouterr().err

    assert adapted.rows == [
        {"date": "2026-06-04", "heart_rate": 80},
        {"date": "2026-06-05", "steps": 1234, "weight_kg": 70.5},
    ]
    assert adapted.skipped == 5  # four bad records above plus the resting heart rate of 10; the heart-rate record once
    assert "steps must be between 0 and 200000" in err
    assert "weight_kg must be in kg, got 'st'" in err
    assert "heart_rate (bpm) must be between 20 and 250, got 300" in err
    assert [r.metric for r in adapted.canonical_records] == ["heart_rate", "steps", "weight_kg"]


def test_a_rejected_observation_does_not_stop_the_import_end_to_end(tmp_path, capsys):
    path = _export(tmp_path, [_steps(count=-5), _steps("2026-06-02T08:00:00Z", 800)])
    db = tmp_path / "health.db"
    init_health_db(path, db, replace=False, source="health-connect")
    out = capsys.readouterr().out

    assert "1 row(s) loaded, 1 skipped" in out
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT date, metric, value FROM daily_metrics").fetchall() == [
            ("2026-06-02", "steps", 800.0)
        ]


# ---- source, timezone and record id survive -------------------------------------------------------------------


def test_source_timezone_and_record_id_survive_on_the_canonical_record(tmp_path):
    record = _steps("2026-06-01T22:30:00Z", 100, origin=WALKER, record_id="s1", startZoneOffset="+02:00")
    (canonical,) = adapt_health_connect(_export(tmp_path, [record])).canonical_records

    assert canonical == CanonicalRecord(
        metric="steps",
        timestamp="2026-06-02T00:30:00",  # naive local time: the instant converted once to the record's own offset
        value=100.0,
        unit="count",
        source=WALKER,
        source_type=None,
        source_record_id="StepsRecord:s1",
        timezone="+02:00",
        quality=None,
    )


@pytest.mark.parametrize(
    ("start", "extra", "timestamp", "timezone"),
    [
        ("2026-06-01T22:30:00Z", {}, "2026-06-01T22:30:00", "UTC"),
        ("2026-06-01T22:30:00Z", {"startZoneOffset": "-08:00"}, "2026-06-01T14:30:00", "-08:00"),
        ("2026-06-01T23:30:00+01:00", {}, "2026-06-01T23:30:00", "+01:00"),
        ("2026-06-01T23:30:00+01:00", {"startZoneOffset": "+02:00"}, "2026-06-02T00:30:00", "+02:00"),
        ("2026-06-01T23:30:00", {}, "2026-06-01T23:30:00", None),  # wall-clock time of an unknown zone
        ("2026-06-01T23:30:00", {"startZoneOffset": "+02:00"}, "2026-06-01T23:30:00", "+02:00"),
        # offsets the contract cannot hold are left out, not rounded to another one; the record still imports
        ("2026-06-01T22:30:00Z", {"startZoneOffset": "+02:00:01"}, "2026-06-02T00:30:01", None),
        ("2026-06-01T22:30:00Z", {"startZoneOffset": "+16:00"}, "2026-06-02T14:30:00", None),
        ("2026-06-01T22:30:00Z", {"startZoneOffset": "bogus"}, "2026-06-01T22:30:00", "UTC"),
    ],
)
def test_the_original_offset_is_kept_when_the_record_states_one(tmp_path, start, extra, timestamp, timezone):
    (canonical,) = adapt_health_connect(_export(tmp_path, [_steps(start, 100, **extra)])).canonical_records
    assert (canonical.timestamp, canonical.timezone) == (timestamp, timezone)


def test_weight_is_converted_before_validation_and_keeps_its_own_offset(tmp_path):
    record = _weight("2026-06-01T22:30:00Z", 150, "pounds", zoneOffset="+02:00")
    (canonical,) = adapt_health_connect(_export(tmp_path, [record])).canonical_records
    assert (canonical.unit, canonical.timezone, canonical.timestamp) == ("kg", "+02:00", "2026-06-02T00:30:00")
    assert canonical.value == pytest.approx(150 * 0.45359237)


def test_heart_rate_samples_each_carry_the_record_offset_and_their_own_id(tmp_path):
    record = _heart_rate(60, 80, startZoneOffset="+02:00", **_meta(WALKER, "h1"))
    first, second = adapt_health_connect(_export(tmp_path, [record])).canonical_records

    assert (first.timestamp, second.timestamp) == ("2026-06-01T10:00:00", "2026-06-01T10:01:00")
    assert first.timezone == second.timezone == "+02:00"
    assert first.source == second.source == WALKER
    assert first.source_record_id != second.source_record_id  # one record, two readings: two ids
    assert first.source_record_id == "HeartRateRecord:h1@2026-06-01T08:00:00Z"


# ---- provenance is never fabricated ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {},
        "not a dict",
        {"dataOrigin": None},
        {"dataOrigin": {}},
        {"dataOrigin": "com.example"},
        {"dataOrigin": {"packageName": ""}},
        {"dataOrigin": {"packageName": "   "}},
        {"dataOrigin": {"packageName": 7}},
        {"id": "", "dataOrigin": {"packageName": None}},
        {"id": "   "},
        {"id": 7},
    ],
)
def test_missing_or_unusable_provenance_is_left_empty(tmp_path, metadata):
    record = _steps(count=300)
    if metadata is not None:
        record["metadata"] = metadata
    adapted = adapt_health_connect(_export(tmp_path, [record]))

    (canonical,) = adapted.canonical_records
    assert canonical.source is None and canonical.source_record_id is None and canonical.source_type is None
    assert adapted.raw_measurements[0]["source"] is None  # the importer stamps its own name later, as before


def test_an_id_is_trimmed_but_never_invented_or_over_long(tmp_path):
    padded = _steps(count=1, record_id="  s1 ")
    huge = _steps("2026-06-02T08:00:00Z", 2, record_id="x" * 300)
    adapted = adapt_health_connect(_export(tmp_path, [padded, huge]))

    assert [r.source_record_id for r in adapted.canonical_records] == ["StepsRecord:s1", None]
    assert adapted.skipped == 0  # a record is not rejected because its id cannot be used


def test_the_same_id_on_two_record_types_gives_two_different_ids(tmp_path):
    records = [_steps(count=10, record_id="f1"), _weight(metadata={"id": "f1"})]
    steps, weight = adapt_health_connect(_export(tmp_path, records)).canonical_records
    assert (steps.source_record_id, weight.source_record_id) == ("StepsRecord:f1", "WeightRecord:f1")


def test_an_id_whose_content_changed_between_exports_no_longer_names_one_record(tmp_path, capsys):
    records = [
        _steps(count=300, record_id="e1"),
        _steps(count=400, record_id="e1"),
        _steps("2026-06-02T08:00:00Z", 5, record_id="ok"),
    ]
    adapted = adapt_health_connect(_export(tmp_path, records))

    assert [r.source_record_id for r in adapted.canonical_records] == [None, None, "StepsRecord:ok"]
    assert adapted.rows[0] == {"date": "2026-06-01", "steps": 700}  # both versions kept, as before
    assert "e1" in capsys.readouterr().err


# ---- origins and unrelated records are not merged -------------------------------------------------------------


def test_records_from_different_origins_stay_separate(tmp_path):
    records = [_steps(count=2000, origin=WALKER, record_id="w1"), _steps(count=2000, origin=TRACKER, record_id="t1")]
    adapted = adapt_health_connect(_export(tmp_path, records))

    assert {(r.source, r.source_record_id) for r in adapted.canonical_records} == {
        (WALKER, "StepsRecord:w1"),
        (TRACKER, "StepsRecord:t1"),
    }
    assert {(m["source"], m["value"]) for m in adapted.raw_measurements} == {(WALKER, 2000), (TRACKER, 2000)}


def test_equal_values_and_times_are_not_deduplicated_without_a_shared_id(tmp_path):
    records = [_steps(count=700), _steps(count=700), _steps(count=700, origin=WALKER), _steps(count=700, origin=WALKER)]
    adapted = adapt_health_connect(_export(tmp_path, records))

    assert len(adapted.canonical_records) == 4
    assert all(r.source_record_id is None for r in adapted.canonical_records)
    assert {(m["source"], m["value"]) for m in adapted.raw_measurements} == {(None, 1400), (WALKER, 1400)}


def test_a_record_exported_twice_is_still_one_canonical_record(tmp_path):
    record = _steps(count=1000, origin=WALKER, record_id="a1")
    adapted = adapt_health_connect(_export(tmp_path, [record, dict(record)]))
    assert len(adapted.canonical_records) == 1
    assert adapted.rows == [{"date": "2026-06-01", "steps": 1000}]


# ---- idempotence, day bucketing and unchanged aggregates ------------------------------------------------------


def _measurements(db):
    with sqlite3.connect(db) as conn:
        return conn.execute(
            "SELECT id, timestamp, metric, value, unit, source, source_type, importer, imported_at FROM measurements "
            "ORDER BY id"
        ).fetchall()


def test_repeated_imports_are_idempotent(tmp_path, capsys):
    path = _export(tmp_path, EVERY_TYPE)
    db = tmp_path / "health.db"
    init_health_db(path, db, replace=False, source="health-connect")
    first = _measurements(db)
    capsys.readouterr()

    init_health_db(path, db, replace=False, source="health-connect")
    out = capsys.readouterr().out

    assert "0 added, 0 updated" in out
    assert _measurements(db) == first
    assert len(first) > 0


def test_stored_rows_keep_the_legacy_shape(tmp_path):
    db = tmp_path / "health.db"
    init_health_db(_export(tmp_path, EVERY_TYPE), db, replace=False, source="health-connect")
    steps = [row for row in _measurements(db) if row[2] == "steps"]

    # one noon day total per origin, no unit, source = the package name, source_type stamped by the pipeline
    assert [(r[1], r[3], r[4], r[5], r[6], r[7]) for r in steps] == [
        ("2026-06-01T12:00:00", 1500.0, None, WALKER, "wearable", "health-connect")
    ]


def test_sleep_crossing_midnight_stays_on_the_day_the_session_started(tmp_path):
    stages = [
        ("STAGE_TYPE_DEEP", "2026-06-01T22:00:00Z", "2026-06-02T00:30:00Z"),
        ("STAGE_TYPE_REM", "2026-06-02T00:30:00Z", "2026-06-02T05:00:00Z"),
        ("STAGE_TYPE_AWAKE", "2026-06-02T05:00:00Z", "2026-06-02T06:00:00Z"),
    ]
    adapted = adapt_health_connect(_export(tmp_path, [_sleep("2026-06-01T22:00:00Z", "2026-06-02T06:00:00Z", stages)]))

    assert adapted.rows == [{"date": "2026-06-01", "sleep_hours": 7.0}]  # 2.5 h + 4.5 h, one day, awake excluded
    assert [r.timestamp for r in adapted.canonical_records] == ["2026-06-01T22:00:00", "2026-06-02T00:30:00"]

    local = _sleep("2026-06-01T22:00:00Z", "2026-06-02T06:00:00Z", stages, startZoneOffset="+02:00")
    shifted = adapt_health_connect(_export(tmp_path, [local], "local.json"))
    assert shifted.rows == [{"date": "2026-06-02", "sleep_hours": 7.0}]  # 00:00 local on the 2nd
    assert [r.timestamp for r in shifted.canonical_records] == ["2026-06-02T00:00:00", "2026-06-02T02:30:00"]


def test_daily_aggregates_are_unchanged_for_a_representative_export(tmp_path):
    adapted = adapt_health_connect(_export(tmp_path, EVERY_TYPE))

    assert adapted.rows == [
        {
            "date": "2026-06-01",
            "steps": 1500,
            "sleep_hours": 6.75,
            "heart_rate": 70,
            "resting_heart_rate": 55,
            "hrv_ms": 45.0,
            "weight_kg": 68.0,
            "workout_minutes": 75,
        },
        {"date": "2026-06-03", "sleep_hours": 2.0},
    ]
    assert adapted.present_columns == [
        "steps",
        "sleep_hours",
        "heart_rate",
        "resting_heart_rate",
        "hrv_ms",
        "weight_kg",
        "workout_minutes",
    ]
    assert adapted.raw_measurements == [
        # Both HRV records state RMSSD (one by record type, one by field name), so the day keeps its pooled mean.
        {
            "timestamp": "2026-06-01T12:00:00",
            "metric": "hrv_ms",
            "value": 45.0,
            "source": None,
            "hrv_algorithm": "rmssd",
            "source_field": "HeartRateVariabilityRecord.heartRateVariabilityRmssd, "
            "HeartRateVariabilityRmssdRecord.heartRateVariabilityMillis",
        },
        {"timestamp": "2026-06-01T12:00:00", "metric": "sleep_hours", "value": 6.75, "source": TRACKER},
        {"timestamp": "2026-06-03T12:00:00", "metric": "sleep_hours", "value": 2.0, "source": None},
        {"timestamp": "2026-06-01T12:00:00", "metric": "steps", "value": 1500, "source": WALKER},
        {"timestamp": "2026-06-01T12:00:00", "metric": "workout_minutes", "value": 75, "source": TRACKER},
    ]
