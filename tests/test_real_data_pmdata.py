"""
Real-data tests: the Fitbit importer against PMData, real Fitbit Versa 2 exports from 16 people.

PMData (Thambawita et al., "PMData: a sports logging dataset", ACM MMSys 2020,
https://doi.org/10.1145/3339825.3394926) is not part of this repository. Its own license.txt says
CC BY-NC 4.0 while some mirrors say CC BY 4.0, and it is real people's health data, so none of it, not even
an excerpt, is committed here. These tests run only when QS_PMDATA_DIR points at a local copy, e.g.

    python scripts/fetch_pmdata.py                       # downloads outside the checkout
    QS_PMDATA_DIR=~/.cache/quantified-self-mcp/pmdata pytest tests/test_real_data_pmdata.py

and are skipped otherwise (as in CI). Every expected value is computed here, directly from the raw Fitbit
files, independently of import_adapters.py. Findings from this data that the importer now handles are pinned
with synthetic records in tests/test_fitbit_adapter.py, so CI covers them without the data.
"""

import contextlib
import io
import json
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from functools import cache
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db import invariant  # noqa: E402
from import_adapters import adapt_fitbit  # noqa: E402
from init_db import init_health_db  # noqa: E402

ROOT = Path(os.environ["QS_PMDATA_DIR"]).expanduser() if os.environ.get("QS_PMDATA_DIR") else None
PARTICIPANTS = sorted(p.name for p in ROOT.iterdir() if (p / "fitbit").is_dir()) if ROOT and ROOT.is_dir() else []

pytestmark = pytest.mark.skipif(
    not PARTICIPANTS, reason="set QS_PMDATA_DIR to a local PMData copy (see docs/fixtures.md)"
)


def _raw(participant: str, name: str) -> list[dict]:
    path = ROOT / participant / "fitbit" / name  # type: ignore[operator]
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


@cache
def _imported(participant: str):
    with contextlib.redirect_stderr(io.StringIO()) as err:
        adapted = adapt_fitbit(ROOT / participant / "fitbit")  # type: ignore[operator]
    return adapted, {row["date"]: row for row in adapted.rows}, err.getvalue()


@pytest.mark.parametrize("participant", PARTICIPANTS)
def test_every_record_is_read(participant):
    adapted, rows, _ = _imported(participant)
    assert adapted.skipped == 0
    assert adapted.unsupported_types == {}
    assert rows


@pytest.mark.parametrize("participant", PARTICIPANTS)
def test_daily_steps_are_the_sum_of_the_minute_counts(participant):
    _, rows, _ = _imported(participant)
    totals: dict[str, float] = defaultdict(float)
    minutes = Counter()
    for record in _raw(participant, "steps.json"):
        totals[record["dateTime"][:10]] += float(record["value"])
        minutes[record["dateTime"]] += 1
    # A few days list some minutes twice, sometimes with different counts (a device clock change or a
    # re-export: the file cannot tell which). Those days are summed as given; every other day must match.
    ambiguous_days = {minute[:10] for minute, n in minutes.items() if n > 1}
    assert len(ambiguous_days) <= 3
    for day, total in totals.items():
        if day not in ambiguous_days:
            assert rows[day]["steps"] == int(round(total)), day


@pytest.mark.parametrize("participant", PARTICIPANTS)
def test_resting_heart_rate_is_fitbits_daily_value(participant):
    _, rows, _ = _imported(participant)
    expected = {
        r["dateTime"][:10]: int(round(r["value"]["value"])) for r in _raw(participant, "resting_heart_rate.json")
    }
    # Fitbit writes 0 (with no date) on days it could not compute one; that is no value, not a value of 0.
    expected = {day: value for day, value in expected.items() if value}
    assert {day: row["resting_heart_rate"] for day, row in rows.items() if "resting_heart_rate" in row} == expected


@pytest.mark.parametrize("participant", PARTICIPANTS)
def test_each_sleep_log_counts_once_and_no_night_exceeds_a_day(participant):
    _, rows, err = _imported(participant)
    logs = _raw(participant, "sleep.json")
    unique = {}
    for log in logs:
        if log["minutesAsleep"] > 0:
            unique.setdefault(log["logId"], log)
    minutes: dict[str, float] = defaultdict(float)
    for log in unique.values():
        minutes[log["dateOfSleep"]] += log["minutesAsleep"]
    expected = {day: round(total / 60, 2) for day, total in minutes.items()}
    got = {day: row["sleep_hours"] for day, row in rows.items() if "sleep_hours" in row}
    assert got == expected
    assert all(hours <= 24 for hours in got.values())
    repeats = sum(1 for log in logs if log["minutesAsleep"] > 0) - len(unique)
    assert (f"repeats {repeats} sleep log(s)" in err) == (repeats > 0)


@pytest.mark.parametrize("participant", PARTICIPANTS)
def test_workout_minutes_are_the_exercise_durations(participant):
    _, rows, _ = _imported(participant)
    expected: dict[str, int] = defaultdict(int)
    for session in _raw(participant, "exercise.json"):
        duration = session.get("activeDuration") or session.get("duration")
        if duration and duration > 0:
            expected[session["startTime"][:10]] += int(round(duration / 60_000))
    expected = {day: minutes for day, minutes in expected.items() if minutes}
    got = {day: row["workout_minutes"] for day, row in rows.items() if "workout_minutes" in row}
    assert got == expected


@pytest.mark.parametrize("participant", [p for p in PARTICIPANTS if (ROOT / p / "fitbit" / "heart_rate.json").exists()])  # type: ignore[operator]
def test_heart_rate_is_the_daily_mean_of_the_samples(participant):
    _, rows, _ = _imported(participant)
    readings: dict[str, list[float]] = defaultdict(list)
    for sample in _raw(participant, "heart_rate.json"):
        readings[sample["dateTime"][:10]].append(float(sample["value"]["bpm"]))
    expected = {day: int(round(sum(v) / len(v))) for day, v in readings.items()}
    assert {day: row["heart_rate"] for day, row in rows.items() if "heart_rate" in row} == expected


def test_one_participant_end_to_end_through_the_database(tmp_path):
    participant = next(p for p in PARTICIPANTS if (ROOT / p / "fitbit" / "sleep.json").exists())
    _, rows, _ = _imported(participant)
    db = tmp_path / "health.db"
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        init_health_db(ROOT / participant / "fitbit", db, False, "fitbit")
    conn = sqlite3.connect(db)
    assert invariant.verify(conn)["status"] == "ok"
    stored = {
        (day, metric): value for day, metric, value in conn.execute("SELECT date, metric, value FROM daily_metrics")
    }
    for day, row in rows.items():
        for metric in ("steps", "resting_heart_rate", "workout_minutes"):
            if metric in row:
                assert stored[(day, metric)] == row[metric], (day, metric)
        if "sleep_hours" in row:
            assert round(stored[(day, "sleep_hours")], 2) == row["sleep_hours"], day
