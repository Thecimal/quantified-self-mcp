"""
Apple Health imports go through the canonical ingestion contract (ingest.py).

Every mapped record (the quantity types and the asleep sleep intervals) is turned into a canonical observation and
validated by ingest.normalize_batch before anything is aggregated or stored. The daily aggregates, the stored raw
observations and the sleep day totals are made of the observations the contract accepted, so the validator is the
only way in. The source (sourceName), the offset each timestamp was written in and, where an app wrote one, its
HKExternalUUID survive on AdaptedImport.canonical_records; the measurements table has no column for the last two, so
no schema changed and the stored rows are what they were.
"""

import dataclasses
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import import_adapters  # noqa: E402
from import_adapters import adapt_apple_health  # noqa: E402
from ingest import CanonicalRecord, NormalizedBatch  # noqa: E402
from ingest import normalize_batch as real_normalize_batch
from init_db import init_health_db  # noqa: E402

WATCH = "Synthetic Watch"
PHONE = "Synthetic Phone"
APP = "Synthetic Sleep App"
Q = "HKQuantityTypeIdentifier"
SLEEP = "HKCategoryTypeIdentifierSleepAnalysis"
ASLEEP = "HKCategoryValueSleepAnalysisAsleepCore"
# HealthKit's HRV record type names its statistic, so every stored HRV reading carries it.
SDNN = {"hrv_algorithm": "sdnn", "source_field": f"{Q}HeartRateVariabilitySDNN"}


def _xml(rtype, source, start, end=None, value=None, unit=None, meta=None):
    attrs = f'type="{rtype}"'
    for key, val in (("sourceName", source), ("unit", unit), ("value", value)):
        if val is not None:
            attrs += f' {key}="{val}"'
    attrs += f' startDate="{start}"' + (f' endDate="{end}"' if end is not None else "")
    entries = "".join(f'<MetadataEntry key="{k}" value="{v}"/>' for k, v in (meta or {}).items())
    return f"<Record {attrs}>{entries}</Record>" if entries else f"<Record {attrs}/>"


def _quantity(kind, value, when, source=WATCH, unit=None, meta=None):
    return _xml(Q + kind, source, when, when, value, unit, meta)


def _steps(value=1000, when="2026-06-01 08:00:00 -0500", source=WATCH, meta=None, unit="count"):
    return _quantity("StepCount", value, when, source, unit, meta)


def _sleep(start, end, source=WATCH, value=ASLEEP, meta=None):
    return _xml(SLEEP, source, start, end, value, None, meta)


def _export(tmp_path, *records, name="export.xml"):
    path = tmp_path / name
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<HealthData locale="en_US">\n'
        + "\n".join(records)
        + "\n</HealthData>\n",
        encoding="utf-8",
    )
    return path


# One of every record type this adapter maps (two sources for steps and sleep), plus things it does not map.
EVERY_TYPE = [
    _steps(1000, "2026-06-01 08:00:00 -0500", WATCH),
    _steps(500, "2026-06-01 09:00:00 -0500", PHONE),
    _quantity("RestingHeartRate", 55, "2026-06-01 06:00:00 -0500", unit="count/min"),
    _quantity("RestingHeartRate", 57, "2026-06-01 07:00:00 -0500", unit="count/min"),
    _quantity("HeartRate", 60, "2026-06-01 08:00:00 -0500", unit="count/min"),
    _quantity("HeartRate", 80, "2026-06-01 09:00:00 -0500", unit="count/min"),
    _quantity("HeartRateVariabilitySDNN", 40, "2026-06-01 06:00:00 -0500", unit="ms"),
    _quantity("HeartRateVariabilitySDNN", 50, "2026-06-01 06:30:00 -0500", unit="ms"),
    _quantity("BodyMass", 150, "2026-06-01 08:00:00 -0500", unit="lb"),
    _quantity("BodyMass", 68, "2026-06-01 20:00:00 -0500", unit="kg"),
    _quantity("AppleExerciseTime", 30, "2026-06-01 07:00:00 -0500", unit="min"),
    _quantity("AppleExerciseTime", 45, "2026-06-01 18:00:00 -0500", unit="min"),
    _quantity("DietaryWater", 0.5, "2026-06-01 12:00:00 -0500", unit="L"),
    _quantity("DietaryWater", 250, "2026-06-01 16:00:00 -0500", unit="mL"),
    _sleep("2026-06-01 22:00:00 -0500", "2026-06-01 23:30:00 -0500", WATCH),
    _sleep("2026-06-01 23:30:00 -0500", "2026-06-02 05:30:00 -0500", WATCH),  # same night, same source
    _sleep("2026-06-01 22:30:00 -0500", "2026-06-02 05:00:00 -0500", APP),
    _sleep("2026-06-01 21:00:00 -0500", "2026-06-02 06:00:00 -0500", WATCH, value="HKCategoryValueSleepAnalysisInBed"),
    _xml(Q + "BodyFatPercentage", WATCH, "2026-06-01 08:00:00 -0500", "2026-06-01 08:00:00 -0500", "0.2", "%"),
    _xml("HKCategoryTypeIdentifierMindfulSession", WATCH, "2026-06-01 08:00:00 -0500", "2026-06-01 08:10:00 -0500"),
    _xml("HKCategoryTypeIdentifierMindfulSession", WATCH, "2026-06-01 09:00:00 -0500", "2026-06-01 09:10:00 -0500"),
]
METRICS_COVERED = {
    "steps",
    "resting_heart_rate",
    "heart_rate",
    "hrv_ms",
    "weight_kg",
    "workout_minutes",
    "water_ml",
    "sleep_hours",
}
MAPPED = 17  # 2 + 2 + 2 + 2 + 2 + 2 + 2 quantity records and the three asleep intervals (InBed is not one)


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
    adapted = adapt_apple_health(_export(tmp_path, *EVERY_TYPE))

    assert {raw["metric"] for raw in seen} == METRICS_COVERED
    assert len(seen) == MAPPED
    assert all(set(raw) <= set(CanonicalRecord.__dataclass_fields__) for raw in seen)
    assert [r.metric for r in adapted.canonical_records] == [raw["metric"] for raw in seen]  # all valid: all kept
    assert adapted.skipped == 0
    assert adapted.unsupported_types == {Q + "BodyFatPercentage": 1, "HKCategoryTypeIdentifierMindfulSession": 2}


def test_what_the_validator_rejects_is_never_aggregated_or_stored(tmp_path, monkeypatch):
    # Fails if the adapter ever bypasses ingest.normalize_batch: a bypass would still aggregate every record.
    def reject_everything(raws):
        return NormalizedBatch([], [(index, "rejected for the test") for index, _ in enumerate(raws)])

    monkeypatch.setattr(import_adapters, "normalize_batch", reject_everything)
    adapted = adapt_apple_health(_export(tmp_path, *EVERY_TYPE))

    assert adapted.rows == [] and adapted.raw_measurements == [] and adapted.canonical_records == []
    assert adapted.present_columns == []
    assert adapted.skipped == MAPPED
    assert sum(adapted.unsupported_types.values()) == 3  # reporting of unmapped types is not the validator's


def test_aggregates_are_computed_from_the_validated_records_not_the_raw_input(tmp_path, monkeypatch):
    def double_steps(raws):
        batch = real_normalize_batch(raws)
        doubled = [dataclasses.replace(r, value=r.value * 2) if r.metric == "steps" else r for r in batch.records]
        return NormalizedBatch(doubled, batch.rejected)

    monkeypatch.setattr(import_adapters, "normalize_batch", double_steps)
    adapted = adapt_apple_health(_export(tmp_path, _steps(1000), _steps(500, "2026-06-01 09:00:00 -0500")))

    assert adapted.rows == [{"date": "2026-06-01", "steps": 3000}]
    assert [m["value"] for m in adapted.raw_measurements] == [2000, 1000]  # the stored rows too


def test_a_validator_rejected_sleep_interval_does_not_reach_the_day_total(tmp_path, monkeypatch):
    def reject_short(raws):
        raws = list(raws)
        rejected = [(i, "too short") for i, raw in enumerate(raws) if raw["value"] <= 1]
        kept = [raw for raw in raws if raw["value"] > 1]
        return NormalizedBatch(real_normalize_batch(kept).records, rejected)

    monkeypatch.setattr(import_adapters, "normalize_batch", reject_short)
    path = _export(
        tmp_path,
        _sleep("2026-06-01 22:00:00 -0500", "2026-06-02 02:00:00 -0500"),
        _sleep("2026-06-02 02:00:00 -0500", "2026-06-02 02:30:00 -0500"),  # 30 minutes: rejected by the stub
    )
    adapted = adapt_apple_health(path)

    assert adapted.rows == [{"date": "2026-06-01", "sleep_hours": 4.0}]
    assert [r.value for r in adapted.canonical_records] == [4.0]
    assert adapted.skipped == 1


def test_invalid_values_and_malformed_timestamps_are_rejected_without_aborting_the_rest(tmp_path, capsys):
    path = _export(
        tmp_path,
        _steps("-5", "2026-06-01 08:00:00 -0500"),  # below the metric's lower bound
        _steps("250000", "2026-06-02 08:00:00 -0500"),  # above its upper bound
        _steps("abc", "2026-06-03 08:00:00 -0500"),  # not a number
        _steps("nan", "2026-06-03 09:00:00 -0500"),  # not finite
        _steps(100, "yesterday at noon"),  # malformed timestamp
        _steps(100, "2026-06-04"),  # a date with no time or offset
        _quantity("HeartRate", 300, "2026-06-04 08:00:00 -0500", unit="count/min"),  # a single reading out of bounds
        _quantity("HeartRate", 80, "2026-06-04 09:00:00 -0500", unit="count/min"),
        _quantity("BodyMass", 150, "2026-06-05 09:00:00 -0500", unit="st"),  # a unit there is no conversion for
        _sleep("2026-06-05 08:00:00 -0500", "2026-06-05 07:00:00 -0500"),  # ends before it starts
        _steps(1234, "2026-06-05 08:00:00 -0500"),
        _quantity("BodyMass", 70.5, "2026-06-05 09:00:00 -0500", unit="kg"),
    )
    adapted = adapt_apple_health(path)
    err = capsys.readouterr().err

    assert adapted.rows == [
        {"date": "2026-06-04", "heart_rate": 80},
        {"date": "2026-06-05", "steps": 1234, "weight_kg": 70.5},
    ]
    assert adapted.skipped == 9
    assert "steps must be between 0 and 200000, got -5.0" in err
    assert "steps must be between 0 and 200000, got 250000.0" in err
    assert "heart_rate (bpm) must be between 20 and 250, got 300.0" in err
    assert "unparseable Apple Health datetime 'yesterday at noon'" in err
    assert "unsupported weight unit 'st'" in err
    assert "ends before it starts" in err
    assert [(r.metric, r.value) for r in adapted.canonical_records] == [
        ("heart_rate", 80.0),
        ("steps", 1234.0),
        ("weight_kg", 70.5),
    ]


# ---- canonical units and bounds are enforced ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "value", "unit"),
    [
        ("StepCount", 100, "km"),
        ("HeartRate", 70, "count/s"),
        ("RestingHeartRate", 55, "kcal"),
        ("HeartRateVariabilitySDNN", 40, "s"),
        ("AppleExerciseTime", 30, "hr"),  # hours need a conversion this adapter does not make
    ],
)
def test_a_unit_that_is_not_the_canonical_one_is_rejected_not_guessed_at(tmp_path, capsys, kind, value, unit):
    path = _export(tmp_path, _quantity(kind, value, "2026-06-01 08:00:00 -0500", unit=unit))
    adapted = adapt_apple_health(path)

    assert adapted.rows == [] and adapted.canonical_records == [] and adapted.raw_measurements == []
    assert adapted.skipped == 1
    assert f"got {unit!r}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("kind", "unit", "spelling"),
    [
        ("StepCount", "count", "count"),
        ("StepCount", None, "count"),  # no unit: the metric name already says it
        ("HeartRate", "count/min", "bpm"),
        ("HeartRate", "bpm", "bpm"),
        ("HeartRateVariabilitySDNN", "ms", "ms"),
        ("AppleExerciseTime", "min", "min"),
    ],
)
def test_canonical_records_carry_the_canonical_unit(tmp_path, kind, unit, spelling):
    adapted = adapt_apple_health(_export(tmp_path, _quantity(kind, 70, "2026-06-01 08:00:00 -0500", unit=unit)))
    (canonical,) = adapted.canonical_records
    assert canonical.unit == spelling


def test_pounds_and_litres_are_converted_before_validation(tmp_path):
    adapted = adapt_apple_health(
        _export(
            tmp_path,
            _quantity("BodyMass", 150, "2026-06-01 08:00:00 -0500", unit="lb"),
            _quantity("DietaryWater", 0.5, "2026-06-01 09:00:00 -0500", unit="L"),
        )
    )
    weight, water = adapted.canonical_records
    assert (weight.metric, weight.unit) == ("weight_kg", "kg")
    assert weight.value == pytest.approx(150 * 0.45359237)
    assert (water.metric, water.unit, water.value) == ("water_ml", "mL", 500.0)
    # the stored raw rows record the converted value with the unit it is now in, as before
    assert [(m["unit"], m["value"]) for m in adapted.raw_measurements] == [("kg", weight.value), ("ml", 500.0)]


def test_a_single_reading_beyond_the_metric_bounds_is_not_averaged_away(tmp_path):
    # 300 and 20 would average to a plausible 160: a reading outside 20..250 is invalid whatever it is rolled into.
    adapted = adapt_apple_health(
        _export(
            tmp_path,
            _quantity("HeartRate", 300, "2026-06-01 08:00:00 -0500", unit="count/min"),
            _quantity("HeartRate", 20, "2026-06-01 09:00:00 -0500", unit="count/min"),
        )
    )
    assert adapted.rows == [{"date": "2026-06-01", "heart_rate": 20}]
    assert adapted.skipped == 1


# ---- source, timezone and record id survive --------------------------------------------------------------------


def test_source_timezone_and_record_id_survive_on_the_canonical_record(tmp_path):
    record = _steps(100, "2026-06-01 22:30:00 -0500", WATCH, meta={"HKExternalUUID": "u-1"})
    (canonical,) = adapt_apple_health(_export(tmp_path, record)).canonical_records

    assert canonical == CanonicalRecord(
        metric="steps",
        timestamp="2026-06-01T22:30:00",  # naive local wall-clock time, as the record states it
        value=100.0,
        unit="count",
        source=WATCH,
        source_type=None,
        source_record_id=f"{WATCH}/{Q}StepCount:u-1",
        timezone="-05:00",
        quality=None,
    )


@pytest.mark.parametrize(
    ("offset", "timezone"),
    [
        ("+0000", "UTC"),
        ("-0500", "-05:00"),
        ("+0200", "+02:00"),
        ("+0530", "+05:30"),
        ("-0930", "-09:30"),
        ("+1400", "+14:00"),
        ("+1430", None),  # beyond what the contract holds: left out, not rounded to another offset
        ("-2300", None),
    ],
)
def test_the_original_offset_is_kept_when_the_contract_can_hold_it(tmp_path, offset, timezone):
    (canonical,) = adapt_apple_health(_export(tmp_path, _steps(100, f"2026-06-01 23:30:00 {offset}"))).canonical_records
    assert canonical.timezone == timezone
    assert canonical.timestamp == "2026-06-01T23:30:00"  # the local wall-clock time, whatever the offset


def test_a_sleep_interval_keeps_its_offset_and_source(tmp_path):
    record = _sleep("2026-06-01 22:00:00 +0200", "2026-06-02 06:00:00 +0200", APP)
    (canonical,) = adapt_apple_health(_export(tmp_path, record)).canonical_records
    assert (canonical.metric, canonical.timestamp, canonical.value, canonical.unit) == (
        "sleep_hours",
        "2026-06-01T22:00:00",
        8.0,
        "h",
    )
    assert (canonical.source, canonical.timezone) == (APP, "+02:00")


@pytest.mark.parametrize("name", [None, "", "   "])
def test_provenance_that_is_missing_is_left_empty_not_invented(tmp_path, name):
    record = _steps(300, source=name)
    adapted = adapt_apple_health(_export(tmp_path, record))

    (canonical,) = adapted.canonical_records
    assert canonical.source is None and canonical.source_record_id is None
    assert canonical.source_type is None and canonical.quality is None
    assert adapted.raw_measurements[0]["source"] is None  # the importer stamps its own name later, as before


def test_an_id_comes_only_from_the_records_own_external_uuid(tmp_path):
    records = [
        _steps(1, "2026-06-01 08:00:00 -0500", meta={"HKExternalUUID": "  u-1 "}),  # trimmed
        _steps(2, "2026-06-01 09:00:00 -0500", meta={"HKWasUserEntered": "1"}),  # other metadata is not an id
        _steps(3, "2026-06-01 10:00:00 -0500", meta={"HKExternalUUID": ""}),
        _steps(4, "2026-06-01 11:00:00 -0500"),
        _steps(5, "2026-06-01 12:00:00 -0500", meta={"HKExternalUUID": "x" * 300}),  # too long to be an id
    ]
    adapted = adapt_apple_health(_export(tmp_path, *records))

    ids = [r.source_record_id for r in adapted.canonical_records]
    assert ids == [f"{WATCH}/{Q}StepCount:u-1", None, None, None, None]
    assert adapted.skipped == 0  # a record is not rejected because its id cannot be used
    assert adapted.rows == [{"date": "2026-06-01", "steps": 15}]


def test_two_different_uuids_on_one_record_are_ambiguous_and_give_no_id(tmp_path):
    path = tmp_path / "export.xml"
    path.write_text(
        "<HealthData>"
        f'<Record type="{Q}StepCount" sourceName="{WATCH}" unit="count" startDate="2026-06-01 08:00:00 -0500" '
        'endDate="2026-06-01 08:00:00 -0500" value="10">'
        '<MetadataEntry key="HKExternalUUID" value="a"/><MetadataEntry key="HKExternalUUID" value="b"/>'
        "</Record></HealthData>",
        encoding="utf-8",
    )
    (canonical,) = adapt_apple_health(path).canonical_records
    assert canonical.source_record_id is None


# ---- source names reach the persisted measurements --------------------------------------------------------------


def _measurements(db, metric=None):
    sql = "SELECT timestamp, metric, value, unit, source, source_type, importer FROM measurements"
    sql += " WHERE metric = ?" if metric else ""
    sql += " ORDER BY metric, timestamp, source, value"
    with sqlite3.connect(db) as conn:
        return conn.execute(sql, (metric,) if metric else ()).fetchall()


def test_source_names_survive_into_the_stored_measurements(tmp_path):
    db = tmp_path / "health.db"
    init_health_db(_export(tmp_path, *EVERY_TYPE), db, replace=False, source="apple-health")

    assert _measurements(db, "steps") == [
        ("2026-06-01T08:00:00", "steps", 1000.0, "count", WATCH, "wearable", "apple-health"),
        ("2026-06-01T09:00:00", "steps", 500.0, "count", PHONE, "wearable", "apple-health"),
    ]
    assert {row[4] for row in _measurements(db)} == {WATCH, PHONE, APP}
    assert {row[4] for row in _measurements(db, "sleep_hours")} == {WATCH, APP}


def test_a_rejected_observation_does_not_stop_the_import_end_to_end(tmp_path, capsys):
    path = _export(tmp_path, _steps(-5), _steps(800, "2026-06-02 08:00:00 -0500"))
    db = tmp_path / "health.db"
    init_health_db(path, db, replace=False, source="apple-health")

    assert "1 row(s) loaded, 1 skipped" in capsys.readouterr().out
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT date, metric, value FROM daily_metrics").fetchall() == [
            ("2026-06-02", "steps", 800.0)
        ]


def test_different_sources_stay_distinct(tmp_path):
    records = [
        _steps(2000, "2026-06-01 08:00:00 -0500", WATCH, meta={"HKExternalUUID": "same"}),
        _steps(2000, "2026-06-01 08:00:00 -0500", PHONE, meta={"HKExternalUUID": "same"}),
    ]
    adapted = adapt_apple_health(_export(tmp_path, *records))

    # one id used by two different sources is two records, not one: ids belong to the source that wrote them
    assert {(r.source, r.source_record_id) for r in adapted.canonical_records} == {
        (WATCH, f"{WATCH}/{Q}StepCount:same"),
        (PHONE, f"{PHONE}/{Q}StepCount:same"),
    }
    assert {(m["source"], m["value"]) for m in adapted.raw_measurements} == {(WATCH, 2000), (PHONE, 2000)}
    assert adapted.rows == [{"date": "2026-06-01", "steps": 4000}]


# ---- duplicates ----------------------------------------------------------------------------------------------------


def test_a_record_exported_twice_does_not_inflate_the_totals(tmp_path):
    record = _steps(1000, meta={"HKExternalUUID": "u-1"})
    night = _sleep("2026-06-01 22:00:00 -0500", "2026-06-02 06:00:00 -0500", meta={"HKExternalUUID": "u-2"})
    adapted = adapt_apple_health(_export(tmp_path, record, record, night, night))

    assert adapted.rows == [{"date": "2026-06-01", "steps": 1000, "sleep_hours": 8.0}]
    assert len(adapted.canonical_records) == 2
    assert [m["value"] for m in adapted.raw_measurements] == [1000, 8.0]
    assert adapted.skipped == 0


def test_a_duplicate_is_counted_once_even_when_the_validator_rejects_it(tmp_path):
    record = _steps(-5, meta={"HKExternalUUID": "u-1"})
    adapted = adapt_apple_health(_export(tmp_path, record, record))
    assert adapted.skipped == 1 and adapted.canonical_records == []


def test_an_id_whose_content_changed_no_longer_names_one_record(tmp_path, capsys):
    records = [
        _steps(300, "2026-06-01 08:00:00 -0500", meta={"HKExternalUUID": "e1"}),
        _steps(400, "2026-06-01 08:00:00 -0500", meta={"HKExternalUUID": "e1"}),
        _steps(5, "2026-06-02 08:00:00 -0500", meta={"HKExternalUUID": "ok"}),
    ]
    adapted = adapt_apple_health(_export(tmp_path, *records))

    assert [r.source_record_id for r in adapted.canonical_records] == [None, None, f"{WATCH}/{Q}StepCount:ok"]
    assert adapted.rows[0] == {"date": "2026-06-01", "steps": 700}  # both versions kept: which is right is unknowable
    assert "e1" in capsys.readouterr().err


def test_equal_values_and_times_are_not_deduplicated_without_an_id(tmp_path):
    # Without an id, two records that look alike may be two genuine readings: nothing is merged or dropped.
    adapted = adapt_apple_health(_export(tmp_path, _steps(700), _steps(700), _steps(700, source=PHONE)))
    assert adapted.rows == [{"date": "2026-06-01", "steps": 2100}]
    assert len(adapted.canonical_records) == 3
    assert all(r.source_record_id is None for r in adapted.canonical_records)


# ---- sleep ----------------------------------------------------------------------------------------------------------


def test_sleep_crossing_midnight_stays_on_the_day_it_started_on(tmp_path):
    record = _sleep("2026-01-14 23:00:00 -0500", "2026-01-15 06:30:00 -0500")
    adapted = adapt_apple_health(_export(tmp_path, record))

    assert adapted.rows == [{"date": "2026-01-14", "sleep_hours": 7.5}]
    assert adapted.raw_measurements == [
        {"timestamp": "2026-01-14T12:00:00", "metric": "sleep_hours", "value": 7.5, "source": WATCH}
    ]
    (canonical,) = adapted.canonical_records
    assert canonical.timestamp == "2026-01-14T23:00:00" and canonical.timezone == "-05:00"


def test_the_day_is_the_one_in_the_records_own_offset_not_utc(tmp_path):
    # 23:30 on the 14th in UTC-8 is the 15th in UTC; the user's day is the 14th.
    adapted = adapt_apple_health(_export(tmp_path, _steps(100, "2026-01-14 23:30:00 -0800")))
    assert adapted.rows == [{"date": "2026-01-14", "steps": 100}]
    assert adapted.raw_measurements[0]["timestamp"] == "2026-01-14T23:30:00"


def test_two_sources_recording_the_same_night_are_not_added_together(tmp_path):
    adapted = adapt_apple_health(
        _export(
            tmp_path,
            _sleep("2026-06-01 22:00:00 -0500", "2026-06-02 04:00:00 -0500", WATCH),
            _sleep("2026-06-01 22:10:00 -0500", "2026-06-02 04:10:00 -0500", APP),
        )
    )

    # 6 h each, one row per source, and no 12 h day row: the projection resolves between the two sources
    assert [(m["source"], m["value"]) for m in adapted.raw_measurements] == [(APP, 6.0), (WATCH, 6.0)]
    assert adapted.rows == [{"date": "2026-06-01"}]  # the day exists, but carries no single sleep total
    assert "sleep_hours" in adapted.present_columns
    assert {r.source for r in adapted.canonical_records} == {WATCH, APP}


def test_one_sources_intervals_make_its_own_day_total(tmp_path):
    adapted = adapt_apple_health(
        _export(
            tmp_path,
            _sleep("2026-06-01 22:00:00 -0500", "2026-06-01 23:30:00 -0500", WATCH),
            _sleep("2026-06-01 23:30:00 -0500", "2026-06-02 05:30:00 -0500", WATCH),
        )
    )
    assert adapted.rows == [{"date": "2026-06-01", "sleep_hours": 7.5}]
    assert [r.value for r in adapted.canonical_records] == [1.5, 6.0]  # the observations, not the total


def test_an_interval_belongs_to_the_day_it_starts_on_as_it_always_did(tmp_path):
    # Each interval is filed under the day it starts on: one that begins after midnight is that next day's,
    # and the observation says so with its own local timestamp.
    adapted = adapt_apple_health(
        _export(
            tmp_path,
            _sleep("2026-06-01 22:00:00 -0500", "2026-06-02 02:00:00 -0500", WATCH),
            _sleep("2026-06-02 02:00:00 -0500", "2026-06-02 05:30:00 -0500", WATCH),
        )
    )
    assert adapted.rows == [
        {"date": "2026-06-01", "sleep_hours": 4.0},
        {"date": "2026-06-02", "sleep_hours": 3.5},
    ]
    assert [r.timestamp for r in adapted.canonical_records] == ["2026-06-01T22:00:00", "2026-06-02T02:00:00"]


def test_a_source_whose_day_total_exceeds_24_hours_is_dropped_whole_and_leaves_no_canonical_records(tmp_path, capsys):
    long_night = [
        _sleep("2026-06-01 00:00:00 -0500", "2026-06-01 20:00:00 -0500", WATCH),
        _sleep("2026-06-01 20:00:00 -0500", "2026-06-02 06:00:00 -0500", WATCH),  # 20 h + 10 h on one day
    ]
    adapted = adapt_apple_health(
        _export(tmp_path, *long_night, _sleep("2026-06-01 22:00:00 -0500", "2026-06-02 04:00:00 -0500", APP))
    )
    err = capsys.readouterr().err

    assert adapted.skipped == 1
    assert f"sleep record for {WATCH} on 2026-06-01" in err
    assert [(m["source"], m["value"]) for m in adapted.raw_measurements] == [(APP, 6.0)]
    assert [r.source for r in adapted.canonical_records] == [APP]
    assert adapted.rows == [{"date": "2026-06-01", "sleep_hours": 6.0}]


def test_a_single_interval_beyond_24_hours_is_rejected_by_the_contract(tmp_path, capsys):
    record = _sleep("2026-06-01 00:00:00 -0500", "2026-06-02 01:00:00 -0500")
    adapted = adapt_apple_health(_export(tmp_path, record))
    assert adapted.skipped == 1 and adapted.canonical_records == [] and adapted.rows == []
    assert (
        f"sleep record for {WATCH} on 2026-06-01: sleep_hours must be between 0 and 24, got 25.0"
        in capsys.readouterr().err
    )


# ---- unsupported records, ordering and batching --------------------------------------------------------------------


def test_unsupported_record_types_are_still_reported_and_never_validated(tmp_path, monkeypatch):
    seen = _spy_on_validator(monkeypatch)
    path = _export(
        tmp_path,
        _xml(Q + "BodyFatPercentage", WATCH, "2026-06-01 08:00:00 -0500", "2026-06-01 08:00:00 -0500", "0.2"),
        _xml(Q + "BodyFatPercentage", WATCH, "2026-06-02 08:00:00 -0500", "2026-06-02 08:00:00 -0500", "0.2"),
        _xml("HKCategoryTypeIdentifierMindfulSession", WATCH, "2026-06-01 08:00:00 -0500", "2026-06-01 08:10:00 -0500"),
        _sleep("2026-06-01 21:00:00 -0500", "2026-06-02 06:00:00 -0500", value="HKCategoryValueSleepAnalysisInBed"),
        "<Record/>",
    )
    adapted = adapt_apple_health(path)

    assert adapted.unsupported_types == {Q + "BodyFatPercentage": 2, "HKCategoryTypeIdentifierMindfulSession": 1}
    assert seen == [] and adapted.canonical_records == [] and adapted.skipped == 0


def test_the_result_does_not_depend_on_how_the_records_are_batched(tmp_path, monkeypatch):
    path = _export(
        tmp_path,
        *EVERY_TYPE,
        _steps(300, "2026-06-03 08:00:00 -0500", meta={"HKExternalUUID": "c1"}),
        _steps(301, "2026-06-03 09:00:00 -0500", meta={"HKExternalUUID": "c1"}),  # changed content, a batch later
        _steps(-9, "2026-06-03 10:00:00 -0500"),
    )
    whole = adapt_apple_health(path)
    monkeypatch.setattr(import_adapters, "_APPLE_BATCH_SIZE", 2)
    split = adapt_apple_health(path)

    assert split == whole
    assert split.skipped == 1
    assert [r.source_record_id for r in split.canonical_records if r.value in (300.0, 301.0)] == [None, None]


# ---- idempotence and unchanged output -------------------------------------------------------------------


def test_repeated_imports_are_idempotent(tmp_path, capsys):
    path = _export(tmp_path, *EVERY_TYPE)
    db = tmp_path / "health.db"
    init_health_db(path, db, replace=False, source="apple-health")
    first = _measurements(db)
    capsys.readouterr()

    init_health_db(path, db, replace=False, source="apple-health")

    assert "0 added, 0 updated" in capsys.readouterr().out
    assert _measurements(db) == first
    assert len(first) > 0


def test_stored_rows_keep_the_legacy_shape(tmp_path):
    db = tmp_path / "health.db"
    init_health_db(_export(tmp_path, *EVERY_TYPE), db, replace=False, source="apple-health")

    assert _measurements(db, "heart_rate") == [
        ("2026-06-01T08:00:00", "heart_rate", 60.0, "count/min", WATCH, "wearable", "apple-health"),
        ("2026-06-01T09:00:00", "heart_rate", 80.0, "count/min", WATCH, "wearable", "apple-health"),
    ]
    # a sleep day total: noon placeholder, no unit, one per source
    assert _measurements(db, "sleep_hours") == [
        ("2026-06-01T12:00:00", "sleep_hours", 6.5, None, APP, "wearable", "apple-health"),
        ("2026-06-01T12:00:00", "sleep_hours", 7.5, None, WATCH, "wearable", "apple-health"),
    ]


def test_daily_aggregates_are_unchanged_for_a_representative_export(tmp_path):
    adapted = adapt_apple_health(_export(tmp_path, *EVERY_TYPE))

    assert adapted.rows == [
        {
            "date": "2026-06-01",
            "steps": 1500,
            "resting_heart_rate": 56,
            "heart_rate": 70,
            "hrv_ms": 45.0,
            "weight_kg": 68.0,
            "workout_minutes": 75,
            "water_ml": 750,
        }
    ]  # two sources slept that night, so there is no single sleep total for the day
    assert adapted.present_columns == [
        "steps",
        "sleep_hours",
        "resting_heart_rate",
        "heart_rate",
        "hrv_ms",
        "weight_kg",
        "workout_minutes",
        "water_ml",
    ]
    assert adapted.skipped == 0
    weight = 150 * 0.45359237
    assert adapted.raw_measurements[:14] == [
        {"timestamp": "2026-06-01T08:00:00", "metric": "steps", "value": 1000.0, "unit": "count", "source": WATCH},
        {"timestamp": "2026-06-01T09:00:00", "metric": "steps", "value": 500.0, "unit": "count", "source": PHONE},
        {
            "timestamp": "2026-06-01T06:00:00",
            "metric": "resting_heart_rate",
            "value": 55.0,
            "unit": "count/min",
            "source": WATCH,
        },
        {
            "timestamp": "2026-06-01T07:00:00",
            "metric": "resting_heart_rate",
            "value": 57.0,
            "unit": "count/min",
            "source": WATCH,
        },
        {
            "timestamp": "2026-06-01T08:00:00",
            "metric": "heart_rate",
            "value": 60.0,
            "unit": "count/min",
            "source": WATCH,
        },
        {
            "timestamp": "2026-06-01T09:00:00",
            "metric": "heart_rate",
            "value": 80.0,
            "unit": "count/min",
            "source": WATCH,
        },
        {"timestamp": "2026-06-01T06:00:00", "metric": "hrv_ms", "value": 40.0, "unit": "ms", "source": WATCH, **SDNN},
        {"timestamp": "2026-06-01T06:30:00", "metric": "hrv_ms", "value": 50.0, "unit": "ms", "source": WATCH, **SDNN},
        {"timestamp": "2026-06-01T08:00:00", "metric": "weight_kg", "value": weight, "unit": "kg", "source": WATCH},
        {"timestamp": "2026-06-01T20:00:00", "metric": "weight_kg", "value": 68.0, "unit": "kg", "source": WATCH},
        {
            "timestamp": "2026-06-01T07:00:00",
            "metric": "workout_minutes",
            "value": 30.0,
            "unit": "min",
            "source": WATCH,
        },
        {
            "timestamp": "2026-06-01T18:00:00",
            "metric": "workout_minutes",
            "value": 45.0,
            "unit": "min",
            "source": WATCH,
        },
        {"timestamp": "2026-06-01T12:00:00", "metric": "water_ml", "value": 500.0, "unit": "ml", "source": WATCH},
        {"timestamp": "2026-06-01T16:00:00", "metric": "water_ml", "value": 250.0, "unit": "mL", "source": WATCH},
    ]
    assert adapted.raw_measurements[14:] == [
        {"timestamp": "2026-06-01T12:00:00", "metric": "sleep_hours", "value": 6.5, "source": APP},
        {"timestamp": "2026-06-01T12:00:00", "metric": "sleep_hours", "value": 7.5, "source": WATCH},
    ]
