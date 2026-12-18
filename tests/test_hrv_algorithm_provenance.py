"""
HRV algorithm provenance and the analytical compatibility boundary.

hrv_ms values share a unit (ms) but not a meaning: Apple Health records SDNN, WHOOP, Oura and Health Connect's
RMSSD record record RMSSD, and several provider fields state no statistic at all. There is no reliable conversion
between SDNN and RMSSD, so these tests require that

  - every HRV observation carries the algorithm its *provider field* states ("sdnn", "rmssd" or "unknown"),
    never one guessed from a device or importer name;
  - the daily projection never averages two algorithms into one day's value;
  - every analysis (baseline, trend, anomalies, comparison, correlation, explain, recent changes, the
    read_health_data summary) refuses, explicitly, to compute over a window whose observations are not one
    statistic -- including observations a source resolution did not pick -- and computes normally when they are;
  - existing databases migrate with every historical HRV value marked unknown, nothing lost.

Each analytical test checks the computed output and the claim decision through the real MCP tools.
"""

import json
import sqlite3
import sys
import zipfile
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastmcp import Client

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from analytics import Point, calculate_trend  # noqa: E402
from db import invariant  # noqa: E402
from eval.agent.runner import loaded_server  # noqa: E402
from import_adapters import (  # noqa: E402
    adapt_apple_health,
    adapt_fitbit,
    adapt_garmin,
    adapt_health_auto_export,
    adapt_health_connect,
    adapt_healthsave,
    adapt_oura,
    adapt_whoop,
)
from init_db import init_health_db  # noqa: E402
from logic import (  # noqa: E402
    SCHEMA_VERSION,
    connect_writable,
    ensure_schema,
    import_measurements,
    insert_measurement,
    statistic_compatibility,
)

INCOMPATIBLE = "[incompatible_statistics]"
D0 = date(2026, 3, 1)  # 30 days of March, then 30 of April
MARCH = (D0, D0 + timedelta(days=29))
APRIL = (D0 + timedelta(days=30), D0 + timedelta(days=59))
BOTH_MONTHS = (MARCH[0], APRIL[1])
APPLE, OURA, GARMIN = "Apple Watch", "Oura", "Garmin"


def _day(n: int) -> str:
    return (D0 + timedelta(days=n)).isoformat()


def _hrv(n, value, source, algorithm=None, field=None, hour=7):
    row = {"timestamp": f"{_day(n)}T{hour:02d}:00:00", "metric": "hrv_ms", "value": value, "unit": "ms"}
    row["source"] = source
    if algorithm is not None:
        row["hrv_algorithm"] = algorithm
    if field is not None:
        row["source_field"] = field
    return row


def _steps(n, value):
    return {"timestamp": f"{_day(n)}T12:00:00", "metric": "steps", "value": value, "source": "Phone"}


def _sdnn(days, start=40.0, slope=0.5, source=APPLE):
    return [
        _hrv(n, start + slope * i, source, "sdnn", "HKQuantityTypeIdentifierHeartRateVariabilitySDNN")
        for i, n in enumerate(days)
    ]


def _rmssd(days, start=70.0, slope=-0.5, source=OURA):
    return [_hrv(n, start + slope * i, source, "rmssd", "sleep.average_hrv") for i, n in enumerate(days)]


def _db(tmp_path, *batches, name="health.db"):
    db = tmp_path / name
    conn = connect_writable(db)
    ensure_schema(conn)
    for importer, rows in batches:
        import_measurements(conn, importer, rows)
    conn.close()
    return db


async def _call(db, tool, arguments):
    with loaded_server(db) as server:
        async with Client(server.mcp) as client:
            return await client.call_tool(tool, arguments, raise_on_error=False)


def _window(lo, hi):
    return {"start_date": lo.isoformat(), "end_date": hi.isoformat()}


def _assert_refused(result, *algorithms):
    assert result.is_error is True
    text = result.content[0].text
    assert text.startswith(INCOMPATIBLE), text
    assert "Nothing was computed" in text
    for algorithm in algorithms:
        assert algorithm in text
    assert result.structured_content is None  # no partial result, no claim


def _mixed_months_db(tmp_path):
    """SDNN (Apple) through March, RMSSD (Oura) through April: each month is one statistic, the two together are not."""
    return _db(tmp_path, ("apple-health", _sdnn(range(30))), ("oura", _rmssd(range(30, 60))))


# ---------------------------------------------------------------------------------------------------------------
# 1-6. Source mappings: the algorithm comes from the provider field
# ---------------------------------------------------------------------------------------------------------------


def _hrv_raws(adapted):
    return [r for r in adapted.raw_measurements if r["metric"] == "hrv_ms"]


def test_apple_health_hrv_is_sdnn_from_its_record_type_and_stored_so(tmp_path):
    xml = tmp_path / "export.xml"
    xml.write_text(
        '<?xml version="1.0"?><HealthData>'
        '<Record type="HKQuantityTypeIdentifierHeartRateVariabilitySDNN" sourceName="Apple Watch" unit="ms" '
        'value="42.5" startDate="2026-03-01 07:00:00 -0500" endDate="2026-03-01 07:00:00 -0500"/>'
        "</HealthData>",
        encoding="utf-8",
    )
    (raw,) = _hrv_raws(adapt_apple_health(xml))
    assert (raw["hrv_algorithm"], raw["source_field"]) == ("sdnn", "HKQuantityTypeIdentifierHeartRateVariabilitySDNN")

    db = tmp_path / "health.db"
    init_health_db(xml, db, False, "apple-health")
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT value, hrv_algorithm FROM measurements WHERE metric = 'hrv_ms'").fetchall() == [
        (42.5, "sdnn")
    ]
    assert conn.execute("SELECT value, hrv_algorithm FROM daily_metrics WHERE metric = 'hrv_ms'").fetchall() == [
        (42.5, "sdnn")
    ]


def test_whoop_hrv_is_rmssd_from_hrv_rmssd_milli():
    adapted = adapt_whoop(REPO_ROOT / "sample_data" / "whoop_sample.json")
    raws = _hrv_raws(adapted)
    assert raws
    assert {(r["hrv_algorithm"], r["source_field"]) for r in raws} == {("rmssd", "recovery.score.hrv_rmssd_milli")}


def test_oura_hrv_is_rmssd_from_average_hrv(tmp_path):
    path = tmp_path / "oura.json"
    path.write_text(json.dumps([{"day": "2026-03-01", "total_sleep_duration": 28800, "average_hrv": 58.5}]))
    (raw,) = _hrv_raws(adapt_oura(path))
    assert (raw["value"], raw["hrv_algorithm"], raw["source_field"]) == (58.5, "rmssd", "sleep.average_hrv")


def test_health_connect_rmssd_record_is_rmssd_and_a_generic_record_stays_unknown(tmp_path):
    records = [
        {
            "recordType": "HeartRateVariabilityRmssdRecord",
            "time": "2026-03-01T06:00:00Z",
            "heartRateVariabilityMillis": 40,
        },
        {"recordType": "HeartRateVariabilityRecord", "time": "2026-03-01T06:30:00Z", "heartRateVariabilityMillis": 90},
    ]
    path = tmp_path / "hc.json"
    path.write_text(json.dumps({"records": records}))
    raws = sorted(_hrv_raws(adapt_health_connect(path)), key=lambda r: r["hrv_algorithm"])
    # Two observations, one per statistic -- never the 65.0 a pooled day mean would have been.
    assert [(r["value"], r["hrv_algorithm"], r["source_field"]) for r in raws] == [
        (40.0, "rmssd", "HeartRateVariabilityRmssdRecord.heartRateVariabilityMillis"),
        (90.0, "unknown", "HeartRateVariabilityRecord.heartRateVariabilityMillis"),
    ]

    db = tmp_path / "health.db"
    init_health_db(path, db, False, "health-connect")
    conn = sqlite3.connect(db)
    value, algorithm, count = conn.execute(
        "SELECT value, hrv_algorithm, raw_measurement_count FROM daily_metrics WHERE metric = 'hrv_ms'"
    ).fetchone()
    assert (value, algorithm, count) == (40.0, "rmssd", 1)  # one statistic's value, not a blend
    assert invariant.verify(conn)["status"] == "ok"


def _garmin_zip(tmp_path, records):
    path = tmp_path / "garmin.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("DI_CONNECT/DI-Connect-Wellness/wellnessActivities.json", json.dumps(records))
    return path


def test_garmin_fields_that_do_not_state_a_statistic_stay_unknown(tmp_path):
    path = _garmin_zip(
        tmp_path,
        [{"calendarDate": "2026-03-01", "hrvValue": 62.3}, {"calendarDate": "2026-03-02", "lastNightAvg": 55.0}],
    )
    raws = sorted(_hrv_raws(adapt_garmin(path)), key=lambda r: r["timestamp"])
    assert [(r["hrv_algorithm"], r["source_field"]) for r in raws] == [
        ("unknown", "hrvValue"),
        ("unknown", "lastNightAvg"),
    ]


def test_garmin_rmssd_field_is_rmssd_and_field_precedence_is_unchanged(tmp_path):
    path = _garmin_zip(
        tmp_path,
        [
            {"calendarDate": "2026-03-01", "rmssd": 48.0},
            # hrvValue has always been read first; a record carrying both keeps that value, and its unknown label.
            {"calendarDate": "2026-03-02", "hrvValue": 61.0, "rmssd": 47.0},
        ],
    )
    raws = sorted(_hrv_raws(adapt_garmin(path)), key=lambda r: r["timestamp"])
    assert [(r["value"], r["hrv_algorithm"], r["source_field"]) for r in raws] == [
        (48.0, "rmssd", "rmssd"),
        (61.0, "unknown", "hrvValue"),
    ]


def test_fitbit_rmssd_fields_are_rmssd_and_a_bare_hrv_value_is_unknown(tmp_path):
    path = tmp_path / "fitbit.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "Takeout/Fitbit/Heart Rate Variability/Daily Heart Rate Variability Summary - 2026-03-01.csv",
            "timestamp,rmssd,coverage\n2026-03-01T00:00:00,48.6,0.92\n",
        )
        zf.writestr(
            "Takeout/Fitbit/Global Export Data/hrv-2026-03-02.json",
            json.dumps([{"dateTime": "2026-03-02", "value": 51.0}]),
        )
        zf.writestr(
            "Takeout/Fitbit/Global Export Data/heart_rate_variability-2026-03-03.json",
            json.dumps([{"dateTime": "2026-03-03", "value": {"rmssd": 49.5}}]),
        )
    raws = sorted(_hrv_raws(adapt_fitbit(path)), key=lambda r: r["timestamp"])
    assert [(r["value"], r["hrv_algorithm"], r["source_field"]) for r in raws] == [
        (48.6, "rmssd", "rmssd"),
        (51.0, "unknown", "value"),
        (49.5, "rmssd", "value.rmssd"),
    ]


def test_healthkit_exports_carry_sdnn(tmp_path):
    hae = tmp_path / "hae.json"
    hae.write_text(
        json.dumps(
            {
                "data": {
                    "metrics": [
                        {
                            "name": "heart_rate_variability",
                            "units": "ms",
                            "data": [{"date": "2026-03-01 07:00:00 +0000", "qty": 45.2, "source": "Apple Watch"}],
                        }
                    ]
                }
            }
        )
    )
    healthsave = tmp_path / "healthsave.csv"
    healthsave.write_text(
        "Date,Metric,Value,Unit,Source\n2026-03-01T07:00:00Z,heart_rate_variability,51.4,ms,Apple Watch\n"
    )
    for adapted in (adapt_health_auto_export(hae), adapt_healthsave(healthsave)):
        (raw,) = _hrv_raws(adapted)
        assert (raw["hrv_algorithm"], raw["source_field"]) == ("sdnn", "heart_rate_variability")


def test_values_with_no_stated_algorithm_are_stored_explicitly_unknown(tmp_path):
    csv_path = tmp_path / "health.csv"
    csv_path.write_text("date,hrv_ms\n2026-03-01,44.0\n")
    db = tmp_path / "health.db"
    init_health_db(csv_path, db, False, "csv")
    conn = connect_writable(db)
    insert_measurement(conn, "2026-03-02T07:00:00", "hrv_ms", 45.0, source="manual")
    insert_measurement(conn, "2026-03-02T08:00:00", "steps", 100)
    rows = dict(conn.execute("SELECT metric || date(timestamp), hrv_algorithm FROM measurements"))
    assert rows == {"hrv_ms2026-03-01": "unknown", "hrv_ms2026-03-02": "unknown", "steps2026-03-02": None}


def test_an_invalid_algorithm_is_rejected_on_every_write_path(tmp_path):
    conn = connect_writable(tmp_path / "health.db")
    ensure_schema(conn)
    with pytest.raises(ValueError, match="hrv_algorithm"):
        import_measurements(conn, "x", [_hrv(0, 40.0, APPLE, "sdnn2")])
    with pytest.raises(ValueError, match="hrv_ms only"):
        insert_measurement(conn, "2026-03-01T07:00:00", "steps", 100, hrv_algorithm="sdnn")
    with pytest.raises(sqlite3.IntegrityError, match="invalid hrv_algorithm"):
        conn.execute(
            "INSERT INTO measurements (timestamp, metric, value, hrv_algorithm) "
            "VALUES ('2026-03-01T07:00:00', 'hrv_ms', 1, 'x')"
        )
    assert conn.execute("SELECT COUNT(*) FROM measurements").fetchone()[0] == 0


# ---------------------------------------------------------------------------------------------------------------
# Daily aggregation never blends algorithms
# ---------------------------------------------------------------------------------------------------------------


def test_one_source_writing_two_algorithms_on_one_day_is_never_averaged(tmp_path):
    # The same source name through two importers: HealthKit's SDNN copy and Oura's own RMSSD.
    db = _db(
        tmp_path,
        ("apple-health", [_hrv(0, 40.0, OURA, "sdnn", "HKQuantityTypeIdentifierHeartRateVariabilitySDNN")]),
        ("oura", [_hrv(0, 80.0, OURA, "rmssd", "sleep.average_hrv", hour=8)]),
    )
    conn = sqlite3.connect(db)
    value, algorithm, count = conn.execute(
        "SELECT value, hrv_algorithm, raw_measurement_count FROM daily_metrics WHERE metric = 'hrv_ms'"
    ).fetchone()
    assert (value, count) in ((40.0, 1), (80.0, 1)) and value != 60.0
    assert algorithm == {40.0: "sdnn", 80.0: "rmssd"}[value]
    assert invariant.verify(conn)["status"] == "ok"
    # The trigger path and the set-based rebuild agree.
    before = conn.execute("SELECT date, metric, value, hrv_algorithm FROM daily_metrics").fetchall()
    invariant.repair(conn)
    assert conn.execute("SELECT date, metric, value, hrv_algorithm FROM daily_metrics").fetchall() == before


def test_triggers_keep_algorithms_apart_for_single_inserts(tmp_path):
    conn = connect_writable(tmp_path / "health.db")
    ensure_schema(conn)
    insert_measurement(conn, "2026-03-01T07:00:00", "hrv_ms", 30.0, source="Ring", hrv_algorithm="rmssd")
    insert_measurement(conn, "2026-03-01T09:00:00", "hrv_ms", 50.0, source="Ring", hrv_algorithm="rmssd")
    insert_measurement(conn, "2026-03-01T08:00:00", "hrv_ms", 99.0, source="Ring", hrv_algorithm="sdnn")
    value, algorithm, count = conn.execute(
        "SELECT value, hrv_algorithm, raw_measurement_count FROM daily_metrics WHERE metric = 'hrv_ms'"
    ).fetchone()
    # The RMSSD group observed more distinct hours (07, 09 vs 08), so it wins; its mean is of RMSSD readings only,
    # never 59.7, the mean of all three.
    assert (value, algorithm, count) == (40.0, "rmssd", 2)
    assert invariant.verify(conn)["status"] == "ok"


async def test_aggregate_preview_reproduces_the_stored_per_algorithm_value(tmp_path):
    conn = connect_writable(tmp_path / "health.db")
    ensure_schema(conn)
    insert_measurement(conn, f"{_day(0)}T07:00:00", "hrv_ms", 30.0, source="Ring", hrv_algorithm="rmssd")
    insert_measurement(conn, f"{_day(0)}T09:00:00", "hrv_ms", 50.0, source="Ring", hrv_algorithm="rmssd")
    insert_measurement(conn, f"{_day(0)}T08:00:00", "hrv_ms", 99.0, source="Ring", hrv_algorithm="sdnn")
    conn.close()
    payload = (await _call(tmp_path / "health.db", "aggregate_measurements", {"date": _day(0)})).structured_content
    assert payload["aggregated"]["hrv_ms"] == payload["row"]["hrv_ms"] == 40.0  # never 59.7, the blend


# ---------------------------------------------------------------------------------------------------------------
# 8-9. Single-algorithm analyses compute normally and say which statistic they used
# ---------------------------------------------------------------------------------------------------------------


async def test_sdnn_only_trend_is_computed_from_sdnn_values(tmp_path):
    db = _mixed_months_db(tmp_path)
    result = await _call(db, "calculate_metric_trend", {"metric": "hrv_ms", **_window(*MARCH)})
    assert result.is_error is False
    payload = result.structured_content
    expected = calculate_trend([Point(D0 + timedelta(days=i), 40.0 + 0.5 * i) for i in range(30)])
    assert payload["trend"]["direction"] == "increasing" == expected["direction"]
    assert payload["trend"]["slope_per_day"] == expected["slope_per_day"] == 0.5
    assert payload["hrv_algorithm"] == "sdnn"
    assert payload["claim"]["decision"]["tier"] in {
        "insufficient",
        "suggestive",
        "detectable_not_meaningful",
        "supported",
    }


async def test_rmssd_only_trend_is_computed_from_rmssd_values(tmp_path):
    db = _mixed_months_db(tmp_path)
    result = await _call(db, "calculate_metric_trend", {"metric": "hrv_ms", **_window(*APRIL)})
    assert result.is_error is False
    payload = result.structured_content
    assert payload["trend"]["direction"] == "decreasing"
    assert payload["trend"]["slope_per_day"] == -0.5
    assert payload["hrv_algorithm"] == "rmssd"


async def test_two_sources_of_one_algorithm_are_compatible(tmp_path):
    db = _db(tmp_path, ("whoop", _rmssd(range(0, 30, 2), source="WHOOP")), ("oura", _rmssd(range(1, 30, 2))))
    result = await _call(db, "get_baseline", {"metric": "hrv_ms", **_window(*MARCH)})
    assert result.is_error is False
    assert result.structured_content["hrv_algorithm"] == "rmssd"
    assert result.structured_content["baseline"]["n"] == 30


# ---------------------------------------------------------------------------------------------------------------
# 10-13. Mixed SDNN/RMSSD analyses are refused, with nothing computed
# ---------------------------------------------------------------------------------------------------------------


async def test_mixed_sdnn_rmssd_trend_is_refused(tmp_path):
    db = _mixed_months_db(tmp_path)
    result = await _call(db, "calculate_metric_trend", {"metric": "hrv_ms", **_window(*BOTH_MONTHS)})
    _assert_refused(result, "sdnn from Apple Watch", "rmssd from Oura")


async def test_mixed_baseline_is_refused_even_when_source_priority_hides_one_algorithm(tmp_path):
    # Both devices every day; a source priority makes the projection read Apple (SDNN) on every day, so the series
    # handed to the analysis would *look* single-algorithm. The RMSSD observations still exist in the window, so
    # the analysis is refused rather than computed from whichever observations were left.
    db = _db(tmp_path, ("apple-health", _sdnn(range(30))), ("oura", _rmssd(range(30))))
    conn = connect_writable(db)
    invariant.set_source_priority(conn, "hrv_ms", [APPLE])
    assert {r[0] for r in conn.execute("SELECT hrv_algorithm FROM daily_metrics WHERE metric = 'hrv_ms'")} == {"sdnn"}
    conn.close()
    result = await _call(db, "get_baseline", {"metric": "hrv_ms", **_window(*MARCH)})
    _assert_refused(result, "sdnn", "rmssd")


async def test_mixed_anomaly_detection_is_refused(tmp_path):
    db = _mixed_months_db(tmp_path)
    result = await _call(db, "detect_metric_anomalies", {"metric": "hrv_ms", **_window(*BOTH_MONTHS)})
    _assert_refused(result, "sdnn", "rmssd")


async def test_mixed_correlation_is_refused_on_either_side(tmp_path):
    db = _db(
        tmp_path,
        ("apple-health", _sdnn(range(30))),
        ("oura", _rmssd(range(30, 60))),
        ("phone", [_steps(n, 5000 + 100 * n) for n in range(60)]),
    )
    for a, b in (("hrv_ms", "steps"), ("steps", "hrv_ms")):
        result = await _call(db, "find_metric_correlation", {"metric_a": a, "metric_b": b, **_window(*BOTH_MONTHS)})
        _assert_refused(result, "sdnn", "rmssd")
    # One month is one statistic: the correlation is computed, and labelled.
    result = await _call(db, "find_metric_correlation", {"metric_a": "hrv_ms", "metric_b": "steps", **_window(*MARCH)})
    assert result.is_error is False
    assert result.structured_content["n"] == 30 and result.structured_content["hrv_algorithm"] == "sdnn"
    assert result.structured_content["claim"]["decision"]["tier"]


async def test_comparing_an_sdnn_period_with_an_rmssd_period_is_refused(tmp_path):
    db = _mixed_months_db(tmp_path)
    periods = {
        "metric": "hrv_ms",
        "period_a_start": APRIL[0].isoformat(),
        "period_a_end": APRIL[1].isoformat(),
        "period_b_start": MARCH[0].isoformat(),
        "period_b_end": MARCH[1].isoformat(),
    }
    # Each period is one statistic on its own; together they are two.
    _assert_refused(await _call(db, "compare_metric_periods", periods), "sdnn", "rmssd")


async def test_explain_refuses_a_mixed_hrv_and_leaves_mixed_hrv_out_of_other_explanations(tmp_path):
    db = _db(
        tmp_path,
        ("apple-health", _sdnn(range(30))),
        ("oura", _rmssd(range(30, 60))),
        ("phone", [_steps(n, 5000 + 100 * n) for n in range(60)]),
    )
    _assert_refused(await _call(db, "explain_metric_change", {"metric": "hrv_ms", "date": _day(59)}), "sdnn")
    result = await _call(db, "explain_metric_change", {"metric": "steps", "date": _day(59)})
    assert result.is_error is False
    payload = result.structured_content
    assert all(c["metric_b"] != "hrv_ms" for c in payload["correlated_metrics"])
    assert [m["metric"] for m in payload["incompatible_metrics"]] == ["hrv_ms"]
    assert payload["incompatible_metrics"][0]["hrv_algorithms"] == ["rmssd", "sdnn"]
    assert any("hrv_ms was not tested for correlation" in fact for fact in payload["narrative_facts"])


async def test_recent_changes_skip_a_mixed_hrv_and_report_it(tmp_path):
    today = date.today()

    def iso(days_ago, hour):
        return f"{(today - timedelta(days=days_ago)).isoformat()}T{hour:02d}:00:00"

    apple = [
        {"timestamp": iso(n, 7), "metric": "hrv_ms", "value": 40.0, "source": APPLE, "hrv_algorithm": "sdnn"}
        for n in range(35, 6, -1)
    ]
    oura = [
        {"timestamp": iso(n, 7), "metric": "hrv_ms", "value": 80.0, "source": OURA, "hrv_algorithm": "rmssd"}
        for n in range(6, -1, -1)
    ]
    steps = [
        {"timestamp": iso(n, 12), "metric": "steps", "value": 4000.0 if n > 6 else 9000.0, "source": "Phone"}
        for n in range(35, -1, -1)
    ]
    db = _db(tmp_path, ("apple-health", apple), ("oura", oura), ("phone", steps))
    result = await _call(db, "get_recent_changes", {"days": 7})
    assert result.is_error is False
    payload = result.structured_content
    # A naive scan would report HRV "up 100%": a switch from SDNN to RMSSD, not a change in the person.
    assert all(c["metric"] != "hrv_ms" for c in payload["changes"])
    assert any(c["metric"] == "steps" and c["kind"] == "shift" for c in payload["changes"])
    assert [m["metric"] for m in payload["incompatible_metrics"]] == ["hrv_ms"]


# ---------------------------------------------------------------------------------------------------------------
# 14. Unknown is incompatible with everything but itself, from one provenance
# ---------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("known", ["sdnn", "rmssd"])
async def test_unknown_alongside_a_known_algorithm_is_refused(tmp_path, known):
    known_rows = _sdnn(range(0, 30, 2)) if known == "sdnn" else _rmssd(range(0, 30, 2))
    db = _db(tmp_path, ("x", known_rows), ("csv", [_hrv(n, 50.0, None) for n in range(1, 30, 2)]))
    _assert_refused(await _call(db, "get_baseline", {"metric": "hrv_ms", **_window(*MARCH)}), "unknown", known)


async def test_unknown_values_from_different_fields_are_not_merged(tmp_path):
    rows = [_hrv(n, 60.0, GARMIN, field="hrvValue") for n in range(0, 30, 2)]
    rows += [_hrv(n, 45.0, GARMIN, field="lastNightAvg") for n in range(1, 30, 2)]
    db = _db(tmp_path, ("garmin", rows))
    result = await _call(db, "calculate_metric_trend", {"metric": "hrv_ms", **_window(*MARCH)})
    _assert_refused(result, "field hrvValue", "field lastNightAvg")


async def test_unknown_from_one_provenance_is_computed_and_labelled_unknown(tmp_path):
    db = _db(tmp_path, ("garmin", [_hrv(n, 60.0 + n % 3, GARMIN, field="hrvValue") for n in range(30)]))
    result = await _call(db, "get_baseline", {"metric": "hrv_ms", **_window(*MARCH)})
    assert result.is_error is False
    assert result.structured_content["hrv_algorithm"] == "unknown"
    assert result.structured_content["baseline"]["n"] == 30


# ---------------------------------------------------------------------------------------------------------------
# Listing tools: values are returned, labelled, and never summarised across algorithms
# ---------------------------------------------------------------------------------------------------------------


async def test_read_health_data_returns_rows_but_no_combined_hrv_summary(tmp_path):
    db = _db(
        tmp_path,
        ("apple-health", _sdnn(range(30))),
        ("oura", _rmssd(range(30, 60))),
        ("phone", [_steps(n, 5000) for n in range(60)]),
    )
    result = await _call(db, "read_health_data", _window(*BOTH_MONTHS))
    payload = result.structured_content
    assert sum(r["hrv_ms"] is not None for r in payload["rows"]) == 60  # every stored value is still there
    assert payload["summary"]["hrv_ms"] == {"avg": None, "min": None, "max": None}
    assert payload["summary"]["steps"]["avg"] == 5000  # other metrics unaffected
    compat = payload["hrv_compatibility"]
    assert compat["compatible"] is False and compat["hrv_algorithms"] == ["rmssd", "sdnn"]
    assert {(g["hrv_algorithm"], g["source"], g["days"]) for g in compat["groups"]} == {
        ("sdnn", APPLE, 30),
        ("rmssd", OURA, 30),
    }
    # One month is one statistic: summarised as usual.
    march = (await _call(db, "read_health_data", _window(*MARCH))).structured_content
    assert march["summary"]["hrv_ms"]["avg"] == 47.2  # mean of 40.0..54.5 is 47.25, reported to 0.1
    assert march["hrv_compatibility"]["compatible"] is True


async def test_metric_history_labels_every_point_with_its_algorithm(tmp_path):
    db = _mixed_months_db(tmp_path)
    payload = (await _call(db, "get_metric_history", {"metric": "hrv_ms", **_window(*BOTH_MONTHS)})).structured_content
    assert len(payload["points"]) == 60
    by_date = payload["hrv_algorithm_by_date"]
    assert by_date[_day(0)] == "sdnn" and by_date[_day(59)] == "rmssd"
    assert payload["hrv_compatibility"]["compatible"] is False


# ---------------------------------------------------------------------------------------------------------------
# 15. Source-level observations keep their own algorithm
# ---------------------------------------------------------------------------------------------------------------


async def test_source_level_observations_keep_their_algorithms(tmp_path):
    db = _db(tmp_path, ("apple-health", _sdnn([0])), ("oura", _rmssd([0])))
    provenance = (await _call(db, "get_metric_provenance", {"metric": "hrv_ms", "date": _day(0)})).structured_content
    assert {(s["source"], s["hrv_algorithm"], s["value"]) for s in provenance["sources"]} == {
        (APPLE, "sdnn", 40.0),
        (OURA, "rmssd", 70.0),
    }
    # 40 vs 70 is two different statistics, not two sources disagreeing about one.
    assert provenance["conflict"] is False
    rows = (await _call(db, "read_measurements", {"metric": "hrv_ms"})).structured_content["measurements"]
    assert {(r["source"], r["hrv_algorithm"], r["source_field"]) for r in rows} == {
        (APPLE, "sdnn", "HKQuantityTypeIdentifierHeartRateVariabilitySDNN"),
        (OURA, "rmssd", "sleep.average_hrv"),
    }


# ---------------------------------------------------------------------------------------------------------------
# 7, 16. Migration of an existing database
# ---------------------------------------------------------------------------------------------------------------


def _downgrade_to_v10(db):
    """Make a current database look exactly like one written by the previous release: no statistic columns, user
    version 10, the projection as it was."""
    conn = sqlite3.connect(db)
    invariant.drop_triggers(conn)
    conn.execute("ALTER TABLE measurements DROP COLUMN hrv_algorithm")
    conn.execute("ALTER TABLE measurements DROP COLUMN source_field")
    conn.execute("ALTER TABLE daily_metrics DROP COLUMN hrv_algorithm")
    conn.execute("PRAGMA user_version = 10")
    conn.commit()
    conn.close()


def _v10_database(tmp_path):
    db = _db(
        tmp_path,
        ("apple-health", _sdnn(range(30))),
        ("garmin", [_hrv(n, 60.0, GARMIN, "rmssd", "rmssd") for n in range(30, 60)]),
        ("phone", [_steps(n, 5000 + n) for n in range(60)]),
    )
    _downgrade_to_v10(db)
    return db


def test_migration_marks_every_historical_hrv_value_unknown_and_loses_nothing(tmp_path):
    db = _v10_database(tmp_path)
    conn = sqlite3.connect(db)
    before = conn.execute(
        "SELECT id, timestamp, metric, value, source, importer FROM measurements ORDER BY id"
    ).fetchall()
    projected = conn.execute("SELECT date, metric, value FROM daily_metrics ORDER BY date, metric").fetchall()
    conn.close()

    conn = connect_writable(db)
    ensure_schema(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    after = conn.execute(
        "SELECT id, timestamp, metric, value, source, importer FROM measurements ORDER BY id"
    ).fetchall()
    assert after == before
    # Garmin's rows are not assumed RMSSD, nor Apple's SDNN: the stored rows never said.
    assert dict(
        conn.execute(
            "SELECT metric, GROUP_CONCAT(DISTINCT COALESCE(hrv_algorithm, '-')) FROM measurements GROUP BY metric"
        )
    ) == {
        "hrv_ms": "unknown",
        "steps": "-",
    }
    assert conn.execute("SELECT date, metric, value FROM daily_metrics ORDER BY date, metric").fetchall() == projected
    assert invariant.verify(conn)["status"] == "ok"
    conn.close()


async def test_migrated_mixed_history_is_refused_until_reimported(tmp_path):
    db = _v10_database(tmp_path)
    conn = connect_writable(db)
    ensure_schema(conn)
    conn.close()
    # Unknown from two provenances: could be two statistics, so not combined.
    result = await _call(db, "calculate_metric_trend", {"metric": "hrv_ms", **_window(*BOTH_MONTHS)})
    _assert_refused(result, "unknown from Apple Watch", "unknown from Garmin")

    # Re-importing with this release records the algorithms the fields state, replacing the unknown rows.
    conn = connect_writable(db)
    stats = import_measurements(conn, "apple-health", _sdnn(range(30)))
    assert stats["updated"] == 30
    import_measurements(conn, "garmin", [_hrv(n, 60.0, GARMIN, "rmssd", "rmssd") for n in range(30, 60)])
    found = statistic_compatibility(conn, "hrv_ms", [BOTH_MONTHS])
    assert found["hrv_algorithms"] == ["rmssd", "sdnn"] and found["compatible"] is False
    conn.close()
    march = await _call(db, "calculate_metric_trend", {"metric": "hrv_ms", **_window(*MARCH)})
    assert march.structured_content["hrv_algorithm"] == "sdnn"


def test_an_interrupted_migration_leaves_data_intact_and_completes_on_the_next_start(tmp_path, monkeypatch):
    db = _v10_database(tmp_path)
    conn = sqlite3.connect(db)
    count = conn.execute("SELECT COUNT(*) FROM measurements").fetchone()[0]
    conn.close()

    real_repair = invariant.repair

    def failing_repair(c):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(invariant, "repair", failing_repair)
    conn = connect_writable(db)
    with pytest.raises(sqlite3.OperationalError):
        ensure_schema(conn)
    conn.close()
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 10  # not marked done
    assert conn.execute("SELECT COUNT(*) FROM measurements").fetchone()[0] == count
    conn.close()

    monkeypatch.setattr(invariant, "repair", real_repair)
    conn = connect_writable(db)
    ensure_schema(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM measurements").fetchone()[0] == count
    assert invariant.verify(conn)["status"] == "ok"
    assert (
        conn.execute("SELECT COUNT(*) FROM measurements WHERE metric = 'hrv_ms' AND hrv_algorithm IS NULL").fetchone()[
            0
        ]
        == 0
    )


def test_a_writer_that_predates_the_column_is_still_read_as_unknown(tmp_path):
    # An older release writing to a migrated database (an INSERT without hrv_algorithm) is accepted, and its value
    # can only ever be grouped as unknown -- never slipped into a known algorithm's series.
    conn = connect_writable(tmp_path / "health.db")
    ensure_schema(conn)
    import_measurements(conn, "apple-health", _sdnn([0]))
    conn.execute(
        "INSERT INTO measurements (timestamp, metric, value, source) VALUES (?, 'hrv_ms', 90, ?)",
        (f"{_day(1)}T07:00:00", APPLE),
    )
    conn.commit()
    found = statistic_compatibility(conn, "hrv_ms", [MARCH])
    assert found["hrv_algorithms"] == ["sdnn", "unknown"] and found["compatible"] is False
    assert invariant.verify(conn)["status"] == "ok"


# ---------------------------------------------------------------------------------------------------------------
# 17. Non-HRV analytics are unchanged
# ---------------------------------------------------------------------------------------------------------------


async def test_non_hrv_analytics_are_identical_with_or_without_mixed_hrv_in_the_database(tmp_path):
    steps = [_steps(n, 5000 + 37 * n + (n % 5) * 300) for n in range(60)]
    plain = _db(tmp_path, ("phone", steps), name="plain.db")
    mixed = _db(
        tmp_path, ("phone", steps), ("apple-health", _sdnn(range(30))), ("oura", _rmssd(range(30, 60))), name="mixed.db"
    )
    calls = [
        ("get_baseline", {"metric": "steps", **_window(*BOTH_MONTHS)}, ("baseline", "claim", "hrv_algorithm")),
        ("calculate_metric_trend", {"metric": "steps", **_window(*BOTH_MONTHS)}, ("trend", "claim", "hrv_algorithm")),
        ("detect_metric_anomalies", {"metric": "steps", **_window(*BOTH_MONTHS)}, ("anomalies", "claim")),
        (
            "compare_metric_periods",
            {
                "metric": "steps",
                "period_a_start": APRIL[0].isoformat(),
                "period_a_end": APRIL[1].isoformat(),
                "period_b_start": MARCH[0].isoformat(),
                "period_b_end": MARCH[1].isoformat(),
            },
            ("delta", "pct_change", "claim"),
        ),
    ]
    for tool, arguments, keys in calls:
        a = (await _call(plain, tool, arguments)).structured_content
        b = (await _call(mixed, tool, arguments)).structured_content
        for key in keys:
            assert a[key] == b[key], (tool, key)
        assert a.get("hrv_algorithm") is None
    conn_a, conn_b = sqlite3.connect(plain), sqlite3.connect(mixed)
    query = (
        "SELECT date, value, raw_measurement_count, resolved_source, source_count, resolution, hrv_algorithm "
        "FROM daily_metrics WHERE metric = 'steps' ORDER BY date"
    )
    assert conn_a.execute(query).fetchall() == conn_b.execute(query).fetchall()
    assert {r[-1] for r in conn_a.execute(query)} == {None}
