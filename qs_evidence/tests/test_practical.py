"""Practical significance: detectable is not the same as large enough to matter."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from metric_registry import METRICS
from qs_evidence import ClaimTier, Dimension, EvidenceProfile, SourceSummary, load_registry, resolve
from qs_evidence import assess as assess_mod

START = date(2026, 5, 1)
CLEAN = SourceSummary(("src",), 0)


def _pts(values, start=START):
    return [(start + timedelta(days=i), v) for i, v in enumerate(values) if v is not None]


def _trend(values, metric="steps", provenance=CLEAN):
    end = START + timedelta(days=len(values) - 1)
    return assess_mod.assess_trend(metric, _pts(values), START, end, provenance=provenance)


def _compare(a, b, metric="steps", provenance_a=CLEAN, provenance_b=CLEAN):
    a_start = START + timedelta(days=len(b))
    return assess_mod.assess_window_comparison(
        metric,
        _pts(a, a_start),
        (a_start, a_start + timedelta(days=len(a) - 1)),
        _pts(b),
        (START, a_start - timedelta(days=1)),
        provenance_a=provenance_a,
        provenance_b=provenance_b,
    )


def _ramp(per_day, n=42, base=8000.0):
    return [base + per_day * i + (i % 5) for i in range(n)]


def _level(mean, n=28):
    return [mean + (i % 5) for i in range(n)]


def test_trivial_but_clean_trend_is_detectable_not_meaningful():
    d = _trend(_ramp(2)).decision
    assert d.tier == ClaimTier.DETECTABLE_NOT_MEANINGFUL
    assert d.limiting_factors == ["change_below_practical_threshold"]


@pytest.mark.parametrize("per_day", [100, -100])
def test_large_clean_trend_is_supported(per_day):
    a = _trend(_ramp(per_day))
    assert a.decision.tier == ClaimTier.SUPPORTED and a.decision.limiting_factors == []
    assert a.profile.get(Dimension.PRACTICAL).details["unit"] == "count"


def test_trivial_period_difference_is_detectable_not_meaningful():
    assert _compare(_level(8100), _level(8000)).decision.tier == ClaimTier.DETECTABLE_NOT_MEANINGFUL


@pytest.mark.parametrize("current", [10000, 6000])
def test_large_clean_period_difference_is_supported(current):
    assert _compare(_level(current), _level(8000)).decision.tier == ClaimTier.SUPPORTED


@pytest.mark.parametrize("values", [[5000.0] * 42, [2000.0, 18000.0] * 21])
def test_no_visible_change_is_not_reported_as_detectable(values):
    d = _trend(values).decision
    assert d.tier == ClaimTier.SUGGESTIVE
    assert "change_within_noise" in d.limiting_factors


def test_difference_exactly_at_the_minimum_counts():
    a = _compare([7.5] * 14, [7.0] * 14, metric="sleep_hours")
    assert a.decision.tier == ClaimTier.SUPPORTED


@pytest.mark.parametrize("metric", ["heart_rate", "hrv_ms", "unknown_metric"])
def test_missing_threshold_never_passes(metric):
    for a in (_trend(_ramp(1, base=60), metric), _compare(_level(90), _level(60), metric)):
        assert a.decision.tier == ClaimTier.SUGGESTIVE
        assert a.decision.limiting_factors == ["practical_not_assessed"]


def test_every_threshold_is_positive_and_the_uncomparable_metrics_have_none():
    assert all(m.min_meaningful_change is None or m.min_meaningful_change > 0 for m in METRICS.values())
    assert {k for k, m in METRICS.items() if m.min_meaningful_change is None} == {"heart_rate", "hrv_ms"}


def test_one_extreme_point_cannot_carry_a_trend():
    values = _ramp(0, n=30)
    values[-1] = 90000.0
    assert _trend(values).decision.tier == ClaimTier.SUGGESTIVE


def test_large_change_inside_noisy_data_is_not_supported():
    noisy_a = [2000.0, 18000.0] * 7
    noisy_b = [1000.0, 17000.0] * 7
    a = _compare(noisy_a, noisy_b)
    assert a.decision.tier == ClaimTier.SUGGESTIVE
    assert "change_within_noise" in a.decision.limiting_factors


def test_poor_coverage_still_caps():
    sparse = [v if i % 2 == 0 else None for i, v in enumerate(_ramp(100))]
    for d in (_trend(sparse).decision, _compare(sparse[:28], _level(20000)).decision):
        assert d.tier == ClaimTier.SUGGESTIVE
        assert "coverage_below_threshold" in d.limiting_factors


def test_too_small_a_sample_stays_insufficient():
    assert _trend(_ramp(500, n=10)).decision.tier == ClaimTier.INSUFFICIENT
    assert _compare(_level(20000, n=5), _level(8000)).decision.tier == ClaimTier.INSUFFICIENT


def test_source_changes_still_cap():
    mixed, other = SourceSummary(("a", "b"), 0), SourceSummary(("other",), 0)
    trend = _trend(_ramp(100), provenance=mixed).decision
    comparison = _compare(_level(10000), _level(8000), provenance_a=other).decision
    assert trend.tier == comparison.tier == ClaimTier.SUGGESTIVE
    assert "source_changed_within_window" in trend.limiting_factors
    assert "source_changed_between_windows" in comparison.limiting_factors


@pytest.mark.parametrize("analysis", ["trend", "window_comparison"])
def test_a_profile_without_a_practical_result_cannot_be_supported(analysis):
    full = _trend(_ramp(100)) if analysis == "trend" else _compare(_level(10000), _level(8000))
    stripped = EvidenceProfile(
        metric="steps",
        analysis=analysis,
        dimensions=[d for d in full.profile.dimensions if d.dimension != Dimension.PRACTICAL],
    )
    d = resolve(stripped, load_registry()[analysis])
    assert d.tier == ClaimTier.SUGGESTIVE and "practical_not_assessed" in d.limiting_factors
