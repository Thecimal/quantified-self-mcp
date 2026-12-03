"""
WHOOP imports go through the canonical ingestion contract (ingest.py): provenance, identity and recovery semantics.

adapt_whoop already routes every observation through ingest.normalize_batch (tests/test_adapters_canonical.py proves
the bypass cases; tests/test_whoop_adapter.py proves the parsing). These tests pin the contract-level guarantees those
leave loose: the exact provider and recovery ids, the exact timezone each record keeps, a recovery being kept or
dropped as one record under the real validator, a recovery whose sleep the contract rejected, a repeated record not
inflating the canonical records, and the local day around midnight.
"""

import copy
import dataclasses
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import import_adapters  # noqa: E402
from import_adapters import adapt_whoop  # noqa: E402
from ingest import CanonicalRecord, NormalizedBatch  # noqa: E402
from ingest import normalize_batch as real_normalize_batch  # noqa: E402

SAMPLE = REPO / "sample_data" / "whoop_sample.json"


def _write(tmp_path, payload, name="whoop.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _sleep(i, start, end, offset="-05:00", light=14_400_000, sws=6_300_000, rem=6_600_000, nap=False, **extra):
    record = {
        "id": i,
        "start": start,
        "end": end,
        "timezone_offset": offset,
        "nap": nap,
        "score_state": "SCORED",
        "score": {
            "stage_summary": {
                "total_in_bed_time_milli": 30_000_000,
                "total_awake_time_milli": 2_400_000,
                "total_light_sleep_time_milli": light,
                "total_slow_wave_sleep_time_milli": sws,
                "total_rem_sleep_time_milli": rem,
            }
        },
    }
    record.update(extra)
    return record


def _recovery(cycle, sleep_id, rhr=52, hrv=61.4, state="SCORED"):
    record = {"cycle_id": cycle, "sleep_id": sleep_id, "score_state": state}
    if state == "SCORED":
        record["score"] = {"recovery_score": 70, "resting_heart_rate": rhr, "hrv_rmssd_milli": hrv}
    return record


def _workout(i, start, end, offset="-05:00", **extra):
    return {"id": i, "start": start, "end": end, "timezone_offset": offset, "sport_id": 1, **extra}


def _night(i="s-1", end="2026-03-02T12:00:00.000Z", offset="-05:00", **kwargs):
    return _sleep(i, "2026-03-02T04:00:00.000Z", end, offset, **kwargs)


# ---- the sample: provenance, timezone and identity of every observation ----------------------------------------


def test_every_observation_of_the_sample_keeps_its_source_timezone_and_provider_identity():
    adapted = adapt_whoop(SAMPLE)

    s1, s2, s3, s4 = (f"{n}{n}{n}{n}{n}{n}{n}{n}-{n}{n}{n}{n}-4{n}{n}{n}-8{n}{n}{n}-{n * 12}" for n in "1234")
    w = "55555555-5555-4555-8555-555555555555"
    assert [
        (c.metric, c.timestamp, c.unit, c.source, c.timezone, c.source_record_id) for c in adapted.canonical_records
    ] == [
        ("hrv_ms", "2026-03-02T07:25:00", "ms", "WHOOP", "-05:00", f"WHOOP/recovery/hrv_ms:1001:{s1}"),
        (
            "resting_heart_rate",
            "2026-03-02T07:25:00",
            "bpm",
            "WHOOP",
            "-05:00",
            f"WHOOP/recovery/resting_heart_rate:1001:{s1}",
        ),
        ("sleep_hours", "2026-03-02T07:25:00", "h", "WHOOP", "-05:00", f"WHOOP/sleep:{s1}"),
        ("workout_minutes", "2026-03-02T18:30:00", "min", "WHOOP", "-05:00", f"WHOOP/workout:{w}"),
        ("hrv_ms", "2026-03-03T06:30:00", "ms", "WHOOP", "-05:00", f"WHOOP/recovery/hrv_ms:1002:{s2}"),
        (
            "resting_heart_rate",
            "2026-03-03T06:30:00",
            "bpm",
            "WHOOP",
            "-05:00",
            f"WHOOP/recovery/resting_heart_rate:1002:{s2}",
        ),
        ("sleep_hours", "2026-03-03T06:30:00", "h", "WHOOP", "-05:00", f"WHOOP/sleep:{s2}"),
        ("sleep_hours", "2026-03-03T13:30:00", "h", "WHOOP", "-05:00", f"WHOOP/sleep:{s3}"),
        ("hrv_ms", "2026-03-05T07:10:00", "ms", "WHOOP", "+02:00", f"WHOOP/recovery/hrv_ms:1003:{s4}"),
        (
            "resting_heart_rate",
            "2026-03-05T07:10:00",
            "bpm",
            "WHOOP",
            "+02:00",
            f"WHOOP/recovery/resting_heart_rate:1003:{s4}",
        ),
        ("sleep_hours", "2026-03-05T07:10:00", "h", "WHOOP", "+02:00", f"WHOOP/sleep:{s4}"),
    ]
    assert [c.value for c in adapted.canonical_records] == pytest.approx(
        [
            61.4,
            52,
            27_300_000 / 3_600_000,
            45,
            58,
            54,
            24_000_000 / 3_600_000,
            1_200_000 / 3_600_000,
            66.2,
            50,
            24_000_000 / 3_600_000,
        ]
    )
    assert all(c.quality is None and c.source_type is None for c in adapted.canonical_records)
    assert adapted.skipped == 0
    assert adapted.unsupported_types == {"unrecognised WHOOP record": 1, "recovery (not scored)": 1}


def test_sleep_counts_only_asleep_stages_and_recovery_hrv_stays_an_rmssd(tmp_path):
    night = _night(light=3_600_000, sws=3_600_000, rem=3_600_000)  # awake and in-bed time in the fixture are ignored
    adapted = adapt_whoop(_write(tmp_path, [night, _recovery(1, "s-1", rhr=48, hrv=75.5)]))

    by_metric = {c.metric: (c.value, c.unit) for c in adapted.canonical_records}
    assert by_metric == {"sleep_hours": (3.0, "h"), "resting_heart_rate": (48.0, "bpm"), "hrv_ms": (75.5, "ms")}


# ---- identity: provider ids, never invented --------------------------------------------------------------------


def test_provider_ids_survive_exactly_and_a_missing_or_unusable_one_is_never_invented(tmp_path):
    records = [
        _sleep("night-1", "2026-03-01T00:00:00.000Z", "2026-03-01T08:00:00.000Z"),
        _workout("w-1", "2026-03-02T12:00:00.000Z", "2026-03-02T12:30:00.000Z"),
        _workout(
            12345, "2026-03-03T12:00:00.000Z", "2026-03-03T12:30:00.000Z"
        ),  # an integer id is still the provider's
        _sleep("   ", "2026-03-04T00:00:00.000Z", "2026-03-04T08:00:00.000Z"),  # blank: usable record, no id
        _sleep("x" * 300, "2026-03-05T00:00:00.000Z", "2026-03-05T08:00:00.000Z"),  # too long to be an id
    ]
    adapted = adapt_whoop(_write(tmp_path, records))

    assert {c.timestamp[:10]: c.source_record_id for c in adapted.canonical_records} == {
        "2026-03-01": "WHOOP/sleep:night-1",
        "2026-03-02": "WHOOP/workout:w-1",
        "2026-03-03": "WHOOP/workout:12345",
        "2026-03-04": None,
        "2026-03-05": None,
    }
    assert adapted.skipped == 0  # an unusable id does not reject the record


def test_recovery_identity_comes_from_its_cycle_and_sleep_and_not_from_its_values(tmp_path):
    def ids(*recoveries):
        adapted = adapt_whoop(_write(tmp_path, [_night(), *recoveries]))
        return {(c.metric, c.source_record_id) for c in adapted.canonical_records if c.metric != "sleep_hours"}

    first = ids(_recovery(7, "s-1", rhr=52, hrv=61.4))
    assert first == {
        ("resting_heart_rate", "WHOOP/recovery/resting_heart_rate:7:s-1"),
        ("hrv_ms", "WHOOP/recovery/hrv_ms:7:s-1"),
    }
    assert ids(_recovery(7, "s-1", rhr=60, hrv=80.0)) == first  # a different reading is still the same recovery
    assert ids(_recovery(8, "s-1")) != first  # another cycle is another recovery


# ---- timezone ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("offset", "timezone", "local"),
    [
        ("-05:00", "-05:00", "2026-03-02T07:00:00"),
        ("+02:00", "+02:00", "2026-03-02T14:00:00"),
        ("+05:30", "+05:30", "2026-03-02T17:30:00"),
        ("+14:00", "+14:00", "2026-03-03T02:00:00"),
        ("+00:00", "UTC", "2026-03-02T12:00:00"),
        ("-00:00", "UTC", "2026-03-02T12:00:00"),
    ],
)
def test_the_original_offset_survives_and_a_recovery_takes_its_sleeps(tmp_path, offset, timezone, local):
    records = [
        _night(offset=offset),
        _recovery(1, "s-1"),
        _workout("w", "2026-03-02T12:00:00.000Z", "2026-03-02T13:00:00.000Z", offset),
    ]
    adapted = adapt_whoop(_write(tmp_path, records))

    assert {c.timezone for c in adapted.canonical_records} == {timezone}
    assert {c.timestamp for c in adapted.canonical_records if c.metric != "workout_minutes"} == {local}


@pytest.mark.parametrize(
    ("end_utc", "offset", "local", "day"),
    [
        ("2026-03-03T04:30:00.000Z", "-05:00", "2026-03-02T23:30:00", "2026-03-02"),  # UTC says the 3rd
        ("2026-03-02T22:30:00.000Z", "+02:00", "2026-03-03T00:30:00", "2026-03-03"),  # UTC says the 2nd
        ("2026-03-03T05:00:00.000Z", "-05:00", "2026-03-03T00:00:00", "2026-03-03"),  # exactly local midnight
        ("2026-03-03T04:59:59.000Z", "-05:00", "2026-03-02T23:59:59", "2026-03-02"),  # a second earlier
    ],
)
def test_the_local_day_is_the_records_own_not_utc_around_midnight(tmp_path, end_utc, offset, local, day):
    adapted = adapt_whoop(_write(tmp_path, [_night(end=end_utc, offset=offset), _recovery(1, "s-1")]))

    assert {c.timestamp for c in adapted.canonical_records} == {local}
    assert adapted.rows == [{"date": day, "sleep_hours": 7.58, "resting_heart_rate": 52, "hrv_ms": 61.4}]


def test_a_workout_is_dated_by_its_local_start_across_midnight(tmp_path):
    start, end = "2026-03-03T04:30:00.000Z", "2026-03-03T05:30:00.000Z"  # 23:30 to 00:30 local, UTC-5
    adapted = adapt_whoop(_write(tmp_path, [_workout("w", start, end)]))

    (c,) = adapted.canonical_records
    assert (c.timestamp, c.value) == ("2026-03-02T23:30:00", 60.0)
    assert adapted.rows == [{"date": "2026-03-02", "workout_minutes": 60}]


# ---- recovery: atomic, and tied to a sleep the contract accepted --------------------------------------------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("resting_heart_rate", 400),
        ("resting_heart_rate", 5),
        ("hrv_rmssd_milli", 5000),
        ("hrv_rmssd_milli", -1),
    ],
)
def test_a_recovery_with_one_value_the_contract_rejects_loses_both(tmp_path, capsys, field, value):
    bad = _recovery(1, "s-1")
    bad["score"][field] = value  # the other value of the pair is perfectly valid
    good = _recovery(2, "s-2", rhr=49, hrv=70.0)
    records = [_night("s-1"), bad, _sleep("s-2", "2026-03-03T04:00:00.000Z", "2026-03-03T12:00:00.000Z"), good]
    adapted = adapt_whoop(_write(tmp_path, records))

    assert adapted.skipped == 1
    assert "must be between" in capsys.readouterr().err
    assert [(c.metric, c.timestamp[:10]) for c in adapted.canonical_records if c.metric != "sleep_hours"] == [
        ("hrv_ms", "2026-03-03"),
        ("resting_heart_rate", "2026-03-03"),
    ]
    assert adapted.rows[0] == {"date": "2026-03-02", "sleep_hours": 7.58}  # neither value of the bad one
    assert [m["metric"] for m in adapted.raw_measurements].count("hrv_ms") == 1


def test_a_recovery_whose_sleep_the_contract_rejected_is_skipped_not_guessed(tmp_path, capsys):
    over_a_day = _night("long", light=90_000_000, sws=0, rem=0)  # 25 h
    adapted = adapt_whoop(_write(tmp_path, [_recovery(1, "long"), over_a_day]))

    assert adapted.skipped == 2  # the sleep, and the recovery that cannot be dated without it
    assert adapted.canonical_records == [] and adapted.rows == [] and adapted.raw_measurements == []
    assert "not a scored sleep in this file" in capsys.readouterr().err


def test_a_recovery_listed_before_its_sleep_gives_the_same_result(tmp_path):
    sleep, recovery = _night(), _recovery(1, "s-1")
    forward = adapt_whoop(_write(tmp_path, [sleep, recovery], "forward.json"))
    backward = adapt_whoop(_write(tmp_path, [recovery, sleep], "backward.json"))

    assert backward == forward
    assert len(forward.canonical_records) == 3


# ---- duplicates --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["sleep", "recovery", "workout"])
def test_a_repeated_record_does_not_inflate_the_aggregates_or_the_canonical_records(tmp_path, kind):
    records = {
        "sleep": _night(),
        "recovery": _recovery(1, "s-1"),
        "workout": _workout("w", "2026-03-02T17:00:00.000Z", "2026-03-02T17:30:00.000Z"),
    }
    once = adapt_whoop(_write(tmp_path, list(records.values()), "once.json"))
    repeated = adapt_whoop(
        _write(tmp_path, [*records.values(), copy.deepcopy(records[kind]), copy.deepcopy(records[kind])], "again.json")
    )

    assert repeated == once
    assert len(once.canonical_records) == 4  # sleep, two recovery values, workout
    assert once.rows == [
        {"date": "2026-03-02", "sleep_hours": 7.58, "resting_heart_rate": 52, "hrv_ms": 61.4, "workout_minutes": 30}
    ]


def test_a_repeated_record_the_contract_rejects_is_counted_once(tmp_path):
    long_workout = _workout("w-long", "2026-03-02T00:00:00.000Z", "2026-03-03T01:00:00.000Z")  # 25 h, over 1440 min
    adapted = adapt_whoop(_write(tmp_path, [long_workout, copy.deepcopy(long_workout)]))

    assert adapted.skipped == 1
    assert adapted.canonical_records == [] and adapted.rows == []


# ---- validation: bounds, accounting, aggregates ---------------------------------------------------------------------


def test_a_mixed_file_keeps_unsupported_and_skipped_accounting_and_imports_the_rest(tmp_path, capsys):
    unscored_sleep = _sleep("b", "2026-03-02T04:00:00.000Z", "2026-03-02T12:00:00.000Z", score_state="PENDING_SCORE")
    unscored_sleep.pop("score")
    pending_workout = _workout(
        "w-ok", "2026-03-02T17:00:00.000Z", "2026-03-02T17:30:00.000Z", score_state="PENDING_SCORE"
    )
    records = [
        _night("a"),
        _recovery(1, "a"),
        unscored_sleep,
        _recovery(2, "b"),  # scored, but its sleep never was: cannot be dated
        _recovery(3, "c", state="UNSCORABLE"),
        _workout("w-long", "2026-03-02T00:00:00.000Z", "2026-03-03T01:00:00.000Z"),  # 25 h
        pending_workout,  # unscored workouts count, as they always did
        _recovery(4, "a", hrv=5000),  # a second recovery for the same night, one value out of bounds
        {"foo": 1},
    ]
    adapted = adapt_whoop(_write(tmp_path, records))

    assert adapted.skipped == 3
    assert adapted.unsupported_types == {
        "sleep (not scored)": 1,
        "recovery (not scored)": 1,
        "unrecognised WHOOP record": 1,
    }
    assert adapted.rows == [
        {"date": "2026-03-02", "sleep_hours": 7.58, "resting_heart_rate": 52, "hrv_ms": 61.4, "workout_minutes": 30}
    ]
    assert len(adapted.canonical_records) == 4
    assert capsys.readouterr().err.count("Skipping a record") == 3


def test_aggregates_are_computed_from_the_validated_records_not_the_raw_input(tmp_path, monkeypatch):
    def double_workouts(raws):
        batch = real_normalize_batch(raws)
        doubled = [
            dataclasses.replace(r, value=r.value * 2) if r.metric == "workout_minutes" else r for r in batch.records
        ]
        return NormalizedBatch(doubled, batch.rejected)

    monkeypatch.setattr(import_adapters, "normalize_batch", double_workouts)
    adapted = adapt_whoop(_write(tmp_path, [_workout("w", "2026-03-02T17:00:00.000Z", "2026-03-02T17:30:00.000Z")]))

    assert adapted.rows == [{"date": "2026-03-02", "workout_minutes": 60}]
    assert [m["value"] for m in adapted.raw_measurements] == [60.0]
    assert all(isinstance(c, CanonicalRecord) for c in adapted.canonical_records)
