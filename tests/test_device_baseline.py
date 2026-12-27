"""get_baseline(device_model=...): only days resting entirely on the requested model, taken unchanged from the
daily_metrics projection. Synthetic data only; drives the real MCP tool."""

import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from db import invariant  # noqa: E402
from eval.agent.runner import loaded_server  # noqa: E402
from logic import connect_writable, ensure_schema, import_measurements  # noqa: E402

pytestmark = pytest.mark.asyncio

TODAY = date.today()
A, B = "Watch4,1", "Watch6,2"
TIERS = ["insufficient", "suggestive", "detectable_not_meaningful", "supported"]


def _row(days_ago, value, model=None, source="Watch", hour=8):
    day = (TODAY - timedelta(days=days_ago)).isoformat()
    row = {"timestamp": f"{day}T{hour:02d}:00:00", "metric": "resting_heart_rate", "value": value, "source": source}
    if model:
        row["device_model"] = model
    return row


def _db(tmp_path, rows, priority=()):
    tmp_path.mkdir(exist_ok=True)
    path = tmp_path / "health.db"
    conn = connect_writable(path)
    ensure_schema(conn)
    if priority:
        invariant.set_source_priority(conn, "*", list(priority))
    import_measurements(conn, "apple-health", rows)
    conn.commit()
    conn.close()
    return path


async def _baseline(path, private="", **args):
    start = (TODAY - timedelta(days=59)).isoformat()
    with loaded_server(path, private_fields=private) as server:
        async with Client(server.mcp) as client:
            result = await client.call_tool(
                "get_baseline",
                {"metric": "resting_heart_rate", "start_date": start, "end_date": TODAY.isoformat(), **args},
            )
    return json.loads(result.content[0].text)


def _two_watches():
    """A for days 30-59 ago at 60 bpm, B for days 0-29 ago at 70 bpm."""
    return [_row(i, 70, B) for i in range(30)] + [_row(i, 60, A) for i in range(30, 60)]


async def test_each_model_gets_its_own_history_without_cross_device_averaging(tmp_path):
    path = _db(tmp_path, _two_watches())
    for model, mean in ((A, 60.0), (B, 70.0)):
        out = await _baseline(path, device_model=model)
        assert out["baseline"] == {"mean": mean, "median": mean, "stdev": 0.0, "n": 30}
        assert out["device_filter"]["device_model"] == model
        assert out["device_filter"]["eligible_observations"] == 30
        assert out["device_filter"]["excluded_other_device_days"] == 30
        assert out["evidence"]["observed_days"] == 30
        assert not any("device_model_changed" in r for r in out["data_health"]["reasons"])


async def test_unfiltered_result_keeps_its_values_shape_and_mixed_sources_protection(tmp_path):
    out = await _baseline(_db(tmp_path, _two_watches()))
    assert out["baseline"]["mean"] == 65.0 and out["baseline"]["n"] == 60
    assert "device_filter" not in out
    assert out["data_health"]["status"] == "MIXED_SOURCES"
    assert "device_model_changed_within_window" in out["claim"]["decision"]["must_state"]


async def test_filter_never_raises_the_evidence_tier(tmp_path):
    path = _db(tmp_path, _two_watches() + [_row(i, 61, source="Ring") for i in range(30, 60)])
    unfiltered = await _baseline(path)
    filtered = await _baseline(path, device_model=B)
    tier = lambda out: TIERS.index(out["claim"]["decision"]["tier"])  # noqa: E731
    assert tier(filtered) <= tier(unfiltered)


async def test_cap_applies_when_the_filtered_claim_alone_would_be_supported(tmp_path):
    other = {7, 29, 46}
    a_rows = [_row(i, 60 + i % 2, A) for i in range(60) if i not in other]
    alone = await _baseline(_db(tmp_path / "alone", a_rows))
    assert alone["claim"]["decision"]["tier"] == "supported"
    out = await _baseline(_db(tmp_path, a_rows + [_row(i, 70, B) for i in other]), device_model=A)
    assert out["claim"]["decision"]["tier"] == "suggestive"
    assert "device_filter_does_not_raise_evidence_tier" in out["claim"]["decision"]["must_state"]


async def test_unknown_and_partly_unknown_days_are_excluded_whole(tmp_path):
    rows = [_row(i, 60, A) for i in range(20)] + [_row(i, 90) for i in range(20, 30)]
    rows += [_row(i, 60, A) for i in range(30, 35)] + [_row(i, 90, hour=9) for i in range(30, 35)]
    out = await _baseline(_db(tmp_path, rows), device_model=A)
    assert out["baseline"]["mean"] == 60.0 and out["baseline"]["n"] == 20
    assert out["device_filter"]["excluded_unknown_device_days"] == 15
    assert out["device_filter"]["not_selected_days"] == 5


async def test_two_known_models_on_one_day_are_not_averaged(tmp_path):
    rows = [_row(1, 60, A), _row(1, 80, B, hour=9)]
    out = await _baseline(_db(tmp_path, rows), device_model=A)
    assert out["baseline"]["n"] == 0
    assert out["device_filter"]["excluded_other_device_days"] == 1


async def test_source_priority_is_not_overridden_by_the_filter(tmp_path):
    rows = [r for i in range(10) for r in (_row(i, 60, A), _row(i, 50, B, source="Ring"))]
    path = _db(tmp_path, rows, priority=["Ring", "Watch"])
    lower = await _baseline(path, device_model=A)
    assert lower["baseline"]["n"] == 0 and lower["device_filter"]["not_selected_days"] == 10
    assert (await _baseline(path, device_model=B))["baseline"]["mean"] == 50.0


async def test_unranked_source_conflict_is_still_reported(tmp_path):
    rows = [r for i in range(10) for r in (_row(i, 60, A), _row(i, 50, B, source="Ring"))]
    out = await _baseline(_db(tmp_path, rows), device_model=B)
    # "Ring" wins the tie-break on source name.
    assert out["baseline"]["n"] == 10
    assert "unranked_source_conflict_in_window" in out["data_health"]["reasons"]


@pytest.mark.parametrize("model", ["Watch9,9", "watch4,1", "Watch"])
async def test_absent_model_is_an_empty_insufficient_result(tmp_path, model):
    out = await _baseline(_db(tmp_path, _two_watches()), device_model=model)
    assert out["baseline"] == {"mean": None, "median": None, "stdev": None, "n": 0}
    assert out["claim"]["decision"]["tier"] == "insufficient"
    assert out["device_filter"]["eligible_days"] == 0


async def test_too_few_device_observations_stay_insufficient(tmp_path):
    rows = [_row(0, 70, B), _row(1, 70, B)] + [_row(i, 60, A) for i in range(2, 60)]
    out = await _baseline(_db(tmp_path, rows), device_model=B)
    assert out["baseline"]["n"] == 2
    assert out["claim"]["decision"]["tier"] == "insufficient"


async def test_blank_model_is_rejected(tmp_path):
    with pytest.raises(ToolError, match="invalid_field"):
        await _baseline(_db(tmp_path, _two_watches()), device_model="  ")


async def test_private_metric_stays_inaccessible(tmp_path):
    with pytest.raises(ToolError, match="private"):
        await _baseline(_db(tmp_path, _two_watches()), private="resting_heart_rate", device_model=A)


async def test_hrv_statistic_is_kept_under_a_device_filter(tmp_path):
    rows = [{**_row(i, 40, A), "metric": "hrv_ms", "unit": "ms", "hrv_algorithm": "rmssd"} for i in range(5)]
    path = _db(tmp_path, rows)
    with loaded_server(path) as server:
        async with Client(server.mcp) as client:
            result = await client.call_tool("get_baseline", {"metric": "hrv_ms", "device_model": A})
    out = json.loads(result.content[0].text)
    assert out["hrv_algorithm"] == "rmssd" and out["baseline"]["n"] == 5
