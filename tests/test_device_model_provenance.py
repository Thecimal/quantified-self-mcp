"""Device model provenance (Issue #99, phase 1): kept when the export states it, NULL otherwise, never derived
from a source or importer name, and a known device change is disclosed."""

import json
from datetime import date

import pytest

from import_adapters import _apple_device_model, adapt_apple_health, adapt_garmin, adapt_health_connect
from logic import (
    SCHEMA_VERSION,
    connect_writable,
    ensure_schema,
    import_measurements,
    projected_source_summary,
    query_measurements,
)
from qs_evidence.provenance import (
    DEVICE_CHANGED_BETWEEN,
    DEVICE_CHANGED_WITHIN,
    SourceSummary,
    evaluate_provenance,
)

WATCH = (
    "&lt;&lt;HKDevice: 0x1&gt;, name:Jane's Watch, manufacturer:Apple Inc., "
    "model:Watch, hardware:Watch6,2, software:9.1&gt;"
)


@pytest.fixture
def conn(tmp_path):
    c = connect_writable(tmp_path / "health.db")
    ensure_schema(c)
    yield c
    c.close()


def _row(day, model=None, source="Watch", value=60, hour=8, metric="resting_heart_rate"):
    row = {"timestamp": f"2026-01-{day:02d}T{hour:02d}:00:00", "metric": metric, "value": value, "source": source}
    if model:
        row["device_model"] = model
    return row


def _summary(conn, first, last, metric="resting_heart_rate"):
    return projected_source_summary(conn, metric, date(2026, 1, first), date(2026, 1, last))


def _apple(tmp_path, *devices):
    records = "".join(
        f'<Record type="HKQuantityTypeIdentifierRestingHeartRate" sourceName="Watch" unit="count/min" value="60" '
        f'startDate="2026-01-0{i} 08:00:00 +0000" endDate="2026-01-0{i} 08:00:00 +0000"'
        + (f' device="{d}"' if d else "")
        + "/>"
        for i, d in enumerate(devices, start=1)
    )
    path = tmp_path / "export.xml"
    path.write_text(f"<HealthData>{records}</HealthData>")
    return adapt_apple_health(path)


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("<<HKDevice: 0x1>, name:X, model:Watch, hardware:Watch6,2, software:9.1>", "Watch6,2"),
        ("<<HKDevice: 0x1>, name:Scale, manufacturer:Acme, model:WS-50>", "WS-50"),
        ("<<HKDevice: 0x1>, name:Apple Watch, model:Watch>", None),  # a family, not a model
        ("<<HKDevice: 0x1>, name:Oura Ring Gen3>", None),  # the user-visible name is never read
        (None, None),
    ],
)
def test_apple_device_description(description, expected):
    assert _apple_device_model(description) == expected


def test_apple_health_model_reaches_the_database_and_missing_stays_null(tmp_path, conn):
    adapted = _apple(tmp_path, WATCH, None)
    import_measurements(conn, "apple-health", adapted.raw_measurements)
    stored = {r["timestamp"][:10]: r for r in query_measurements(conn)}
    assert stored["2026-01-01"]["device_model"] == "Watch6,2"
    assert stored["2026-01-02"]["device_model"] is None
    assert {(r["source"], r["importer"]) for r in stored.values()} == {("Watch", "apple-health")}


def test_health_connect_day_total_is_attributed_only_when_every_record_agrees(tmp_path):
    def steps(day, model, n):
        metadata = {"dataOrigin": {"packageName": "com.walk"}}
        if model:
            metadata["device"] = {"manufacturer": "Google", "model": model}
        start = f"2026-01-0{day}T{8 + n:02d}:00:00Z"
        return {"recordType": "StepsRecord", "startTime": start, "endTime": start, "count": 100, "metadata": metadata}

    path = tmp_path / "hc.json"
    records = [steps(1, "Pixel Watch", 0), steps(1, "Pixel Watch", 1), steps(2, "Pixel Watch", 0), steps(2, None, 1)]
    path.write_text(json.dumps({"records": records}))
    rows = {r["timestamp"][:10]: r for r in adapt_health_connect(path).raw_measurements}
    assert rows["2026-01-01"]["device_model"] == "Pixel Watch"
    assert "device_model" not in rows["2026-01-02"]


def test_garmin_device_name_is_kept_and_its_absence_is_not_filled_from_the_importer(tmp_path):
    activity = {"activityId": 1, "startTimeLocal": "2026-01-01T08:00:00", "durationInSeconds": 600}
    path = tmp_path / "x_summarizedActivities.json"
    path.write_text(json.dumps([activity | {"deviceName": "Forerunner 265"}, activity | {"activityId": 2}]))
    rows = adapt_garmin(path).raw_measurements
    assert sorted((r["source"], r.get("device_model")) for r in rows) == [
        ("Forerunner 265", "Forerunner 265"),
        ("Garmin", None),
    ]


def test_reimport_fills_in_a_model_without_duplicating_rows(conn):
    import_measurements(conn, "apple-health", [_row(1)])
    stats = import_measurements(conn, "apple-health", [_row(1, "Watch6,2")])
    assert (stats["updated"], stats["added"]) == (1, 0)
    assert [r["device_model"] for r in query_measurements(conn)] == ["Watch6,2"]


def test_migration_keeps_history_and_invents_no_identity(tmp_path):
    conn = connect_writable(tmp_path / "old.db")
    ensure_schema(conn)
    import_measurements(conn, "apple-health", [_row(1, source="Apple Watch Series 6")])
    conn.execute("ALTER TABLE measurements DROP COLUMN device_model")
    conn.execute("PRAGMA user_version = 12")
    conn.commit()
    before = conn.execute("SELECT * FROM measurements").fetchall()
    ensure_schema(conn)
    after = conn.execute("SELECT * FROM measurements").fetchall()
    assert [tuple(r) for r in after] == [(*tuple(r), None) for r in before]
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    conn.close()


def test_known_device_switch_under_one_source_name_is_disclosed(conn):
    import_measurements(conn, "apple-health", [_row(1, "Watch4,1"), _row(2, "Watch6,2")])
    summary = _summary(conn, 1, 2)
    assert summary["device_models"] == ["Watch4,1", "Watch6,2"]
    result = evaluate_provenance({"window": SourceSummary.from_mapping(summary)})
    assert result.reason_codes == [DEVICE_CHANGED_WITHIN]

    between = evaluate_provenance(
        {n: SourceSummary.from_mapping(_summary(conn, d, d)) for n, d in (("a", 1), ("b", 2))}, same_metric=True
    )
    assert between.reason_codes == [DEVICE_CHANGED_BETWEEN]


def test_unknown_is_disclosed_but_is_not_a_switch(conn):
    import_measurements(conn, "apple-health", [_row(1, "Watch6,2"), _row(2)])
    summary = _summary(conn, 1, 2)
    assert (summary["device_models"], summary["unknown_device_days"]) == (["Watch6,2"], 1)
    assert evaluate_provenance({"window": SourceSummary.from_mapping(summary)}).reason_codes == []
    assert _summary(conn, 2, 2) == {"sources": ["Watch"], "unranked_conflict_days": 0}


def test_source_priority_ignores_device_model_and_so_does_the_summary_of_losers(conn):
    conn.execute("INSERT INTO source_priority (metric, rank, source) VALUES ('resting_heart_rate', 1, 'Ring')")
    conn.commit()
    import_measurements(conn, "apple-health", [_row(1, "Watch6,2", value=60), _row(1, source="Ring", value=50)])
    assert conn.execute("SELECT value, resolved_source FROM daily_metrics").fetchone()[:] == (50, "Ring")
    assert "device_models" not in _summary(conn, 1, 1)


def test_hrv_statistics_stay_apart_on_one_device_model(conn):
    sdnn = _row(1, "Watch6,2", metric="hrv_ms", value=40) | {"hrv_algorithm": "sdnn"}
    rmssd = _row(1, "Watch6,2", metric="hrv_ms", value=80, hour=9) | {"hrv_algorithm": "rmssd"}
    import_measurements(conn, "apple-health", [sdnn, rmssd])
    assert conn.execute("SELECT value FROM daily_metrics").fetchone()[0] in (40, 80)
