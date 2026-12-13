"""Selectively missing observations must reach the claim a model reads, through a real MCP client.

Coverage alone cannot tell a representative 73% from a 73% that lost every bad night, so missing days are also
tested against the other (non-private) metrics.
"""

import random
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastmcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from qs_evidence.missingness import evaluate_missingness  # noqa: E402
from qs_evidence.models import TIER_RANK, ClaimTier, Status  # noqa: E402

N = 90
START = date(2026, 3, 1)
POOR_SLEEP = set(random.Random(3).sample(range(N), 24))  # scattered, so no clustering check can see it
UNRELATED = set(random.Random(11).sample(range(N), 24))
FACTOR = "missing_correlates_with_sleep_hours"


def _load_server(tmp_path, monkeypatch, private: str = ""):
    monkeypatch.setenv("HEALTH_DB_PATH", str(tmp_path / "health.db"))
    monkeypatch.setenv("HEALTH_PRIVATE_FIELDS", private)
    for mod in ("server", "privacy", "tools.health", "tools.measurements"):
        sys.modules.pop(mod, None)
    import server

    return server


def _seed(server, missing: set[int], start: date = START, n: int = N, shift_from: int | None = None) -> None:
    """Sleep is logged daily and is poor on POOR_SLEEP days; HRV is not logged on the `missing` days."""
    for i in range(n):
        values = {"sleep_hours": (4.0 if i % N in POOR_SLEEP else 7.5) + (i % 3) * 0.1}
        if i not in missing:
            values["hrv_ms"] = (80 if shift_from is not None and i >= shift_from else 50) + (i * 7) % 11
        server.log_daily_metric(date=(start + timedelta(days=i)).isoformat(), **values)


def _range(first: int = 0, last: int = N - 1) -> dict:
    return {
        "start_date": (START + timedelta(days=first)).isoformat(),
        "end_date": (START + timedelta(days=last)).isoformat(),
    }


async def _call(server, tool: str, **args) -> dict:
    async with Client(server.mcp) as c:
        return (await c.call_tool(tool, args)).structured_content


def _missingness(claim: dict) -> dict:
    return next(d for d in claim["profile"]["dimensions"] if d["dimension"] == "missingness")


async def test_representative_gaps_keep_a_supported_baseline(tmp_path, monkeypatch):
    server = _load_server(tmp_path, monkeypatch)
    _seed(server, UNRELATED)
    sc = await _call(server, "get_baseline", metric="hrv_ms", **_range())

    assert sc["claim"]["decision"]["tier"] == "supported"
    assert sc["claim"]["decision"]["must_state"] == []
    assert _missingness(sc["claim"])["details"]["mnar"]["state"] == "no_association_found"


async def test_selectively_missing_days_constrain_the_baseline_claim(tmp_path, monkeypatch):
    server = _load_server(tmp_path, monkeypatch)
    _seed(server, POOR_SLEEP)
    sc = await _call(server, "get_baseline", metric="hrv_ms", **_range())

    assert sc["claim"]["evidence"]["coverage_ratio"] > 0.6  # coverage alone would have passed
    assert sc["claim"]["decision"]["tier"] == "suggestive"
    assert FACTOR in sc["claim"]["decision"]["must_state"]
    assert _missingness(sc["claim"])["status"] == "concern"
    # the metric with no gaps is unaffected
    other = await _call(server, "get_baseline", metric="sleep_hours", **_range())
    assert not any(f.startswith("missing_correlates") for f in other["claim"]["decision"]["must_state"])


async def test_low_coverage_constrains_and_very_low_coverage_blocks(tmp_path, monkeypatch):
    server = _load_server(tmp_path, monkeypatch)
    _seed(server, {i for i in range(N) if i % 2 == 0 or i % 9 == 1})
    low = await _call(server, "get_baseline", metric="hrv_ms", **_range())
    assert low["claim"]["decision"]["tier"] == "suggestive"
    assert "coverage_below_threshold" in low["claim"]["decision"]["must_state"]

    very_low = await _call(server, "get_baseline", metric="hrv_ms", **_range(0, 20))
    assert very_low["claim"]["decision"]["tier"] == "insufficient"


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("calculate_metric_trend", {"metric": "hrv_ms", **_range()}),
        (
            "compare_metric_periods",
            {
                "metric": "hrv_ms",
                "period_a_start": _range(45)["start_date"],
                "period_a_end": _range(45)["end_date"],
                "period_b_start": _range(0, 44)["start_date"],
                "period_b_end": _range(0, 44)["end_date"],
            },
        ),
        ("find_metric_correlation", {"metric_a": "hrv_ms", "metric_b": "sleep_hours", **_range()}),
        ("find_metric_correlation", {"metric_a": "sleep_hours", "metric_b": "hrv_ms", "lag_days": 1, **_range()}),
    ],
)
async def test_every_analysis_that_assesses_missingness_names_the_selective_gap(tmp_path, monkeypatch, tool, args):
    server = _load_server(tmp_path, monkeypatch)
    _seed(server, POOR_SLEEP)
    sc = await _call(server, tool, **args)

    # With a lag, each series' gaps are still judged against the other metrics on the same calendar days.
    assert FACTOR in sc["claim"]["decision"]["must_state"]
    assert TIER_RANK[ClaimTier(sc["claim"]["decision"]["tier"])] <= TIER_RANK[ClaimTier.SUGGESTIVE]


async def test_composite_decision_is_no_stronger_than_the_biased_component(tmp_path, monkeypatch):
    server = _load_server(tmp_path, monkeypatch)
    _seed(server, POOR_SLEEP)
    day = max(i for i in range(N) if i not in POOR_SLEEP)
    sc = await _call(server, "explain_metric_change", metric="hrv_ms", date=_range(day)["start_date"])

    overall = sc["overall_decision"]
    assert FACTOR in overall["must_state"]
    for key in ("baseline_claim", "headline_claim", "trend_claim"):
        assert TIER_RANK[ClaimTier(overall["tier"])] <= TIER_RANK[ClaimTier(sc[key]["decision"]["tier"])]
    assert FACTOR in sc["baseline_claim"]["decision"]["must_state"]


async def test_recent_shift_carries_the_selective_gap(tmp_path, monkeypatch):
    server = _load_server(tmp_path, monkeypatch)
    n = 71  # days=14: 15 recent days after a 56-day baseline
    _seed(
        server,
        {i for i in range(n) if i in POOR_SLEEP},
        start=date.today() - timedelta(days=n - 1),
        n=n,
        shift_from=n - 15,
    )
    sc = await _call(server, "get_recent_changes", days=14)

    shift = next(c for c in sc["changes"] if c["metric"] == "hrv_ms" and c["kind"] == "shift")
    assert FACTOR in shift["claim"]["decision"]["must_state"]


async def test_private_metric_is_never_used_to_judge_missingness(tmp_path, monkeypatch):
    server = _load_server(tmp_path, monkeypatch)
    _seed(server, POOR_SLEEP)
    server = _load_server(tmp_path, monkeypatch, private="sleep_hours")

    for tool in ("get_baseline", "calculate_metric_trend"):
        sc = await _call(server, tool, metric="hrv_ms", **_range())
        assert "sleep_hours" not in str(sc)
        assert _missingness(sc["claim"])["details"]["mnar"]["state"] == "not_assessed"


def test_perfect_separation_without_within_group_spread_is_detected():
    missing = [i in POOR_SLEEP for i in range(N)]
    result = evaluate_missingness(
        [None if m else 1.0 for m in missing], {"sleep": [4.0 if m else 7.5 for m in missing]}
    )
    assert result.status == Status.CONCERN
    assert result.details["mnar"]["associated"]["sleep"]["std_diff"] is None  # infinite is not valid JSON


def test_many_unrelated_covariates_do_not_raise_false_alarms():
    rng = random.Random(5)
    values = [None if i in UNRELATED else 1.0 for i in range(N)]
    covariates = {f"noise_{k}": [rng.gauss(0, 1) for _ in range(N)] for k in range(8)}
    result = evaluate_missingness(values, covariates)
    assert result.status == Status.ADEQUATE
    assert len(result.details["mnar"]["tested"]) == 8
