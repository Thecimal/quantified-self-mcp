"""Practical-significance evaluator (Dimension.PRACTICAL): is a change large enough to matter?

The minimum meaningful change per metric lives in metric_registry, next to the unit it is expressed in. These
are engineering heuristics, NOT clinically validated thresholds. A metric without one is NOT_ASSESSED.

A change is "detectable" here if it is at least NOISE_MULTIPLIER standard errors of the person's own data.
Detectable but below the minimum is NEGLIGIBLE. A change that reaches the minimum is ADEQUATE only if it is also
detectable and, for a trend, a robust Theil-Sen slope reaches the minimum in the same direction, so a few extreme
points cannot carry it. Everything else is WEAK. The standard errors assume independent days, so they understate
the noise in autocorrelated series.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from typing import Any

from metric_registry import METRICS

from .models import Dimension, DimensionResult, Status

NO_THRESHOLD = "no_practical_threshold_for_metric"
TOO_FEW = "too_few_observations_to_assess"
BELOW_MINIMUM = "change_below_practical_threshold"
WITHIN_NOISE = "change_within_noise"
FEW_POINTS = "trend_driven_by_few_points"

NOISE_MULTIPLIER = 2.0
# Above this many points, all pairs get expensive; Theil's split-half pairing is used instead.
MAX_ALL_PAIRS_N = 500


def _result(status: Status, *codes: str, explanation: str, **details: Any) -> DimensionResult:
    return DimensionResult(
        dimension=Dimension.PRACTICAL,
        status=status,
        reason_codes=list(codes),
        details={"explanation": explanation, **details},
    )


def _minimum(metric: str) -> tuple[float, str] | None:
    definition = METRICS.get(metric)
    if definition is None or definition.min_meaningful_change is None:
        return None
    return definition.min_meaningful_change, definition.unit or "points"


def _no_threshold(metric: str) -> DimensionResult:
    explanation = f"No practical-significance threshold is defined for {metric}."
    return _result(Status.NOT_ASSESSED, NO_THRESHOLD, explanation=explanation)


def _reaches(change: float, minimum: float) -> bool:
    return change >= minimum or math.isclose(change, minimum)


def _judge(change: float, standard_error: float, minimum: float, unit: str, **details: Any) -> DimensionResult:
    details = {
        "change": round(change, 4),
        "minimum_meaningful_change": minimum,
        "unit": unit,
        "standard_error": round(standard_error, 4),
        **details,
    }
    size = f"A change of {change:+.3g} {unit}"
    detectable = change != 0 and abs(change) >= NOISE_MULTIPLIER * standard_error
    if not _reaches(abs(change), minimum):
        explanation = f"{size} is below the {minimum:g} {unit} minimum."
        if detectable:
            return _result(Status.NEGLIGIBLE, BELOW_MINIMUM, explanation=explanation, **details)
        # Not even distinguishable from scatter, so "a small change is visible" would overstate it.
        return _result(Status.WEAK, BELOW_MINIMUM, WITHIN_NOISE, explanation=explanation, **details)
    if not detectable:
        explanation = f"{size} does not stand out from day-to-day scatter."
        return _result(Status.WEAK, WITHIN_NOISE, explanation=explanation, **details)
    return _result(Status.ADEQUATE, explanation=f"{size} reaches the {minimum:g} {unit} minimum.", **details)


def _theil_sen(xs: Sequence[int], ys: Sequence[float]) -> float:
    n = len(xs)
    if n <= MAX_ALL_PAIRS_N:
        pairs = ((i, j) for i in range(n) for j in range(i + 1, n))
    else:
        pairs = ((i, i + n // 2) for i in range(n - n // 2))
    return statistics.median((ys[j] - ys[i]) / (xs[j] - xs[i]) for i, j in pairs)


def evaluate_trend_magnitude(metric: str, values: Sequence[float | None]) -> DimensionResult:
    """Fitted (least-squares) change from the first to the last observation. `values` is daily-aligned."""
    threshold = _minimum(metric)
    if threshold is None:
        return _no_threshold(metric)
    minimum, unit = threshold
    points = [(i, v) for i, v in enumerate(values) if v is not None and math.isfinite(v)]
    if len(points) < 3:
        return _result(Status.NOT_ASSESSED, TOO_FEW, explanation="A trend needs at least three observations.")
    xs, ys = [i for i, _ in points], [v for _, v in points]
    x_mean, y_mean = statistics.fmean(xs), statistics.fmean(ys)
    sxx = sum((x - x_mean) ** 2 for x in xs)
    slope = sum((x - x_mean) * (y - y_mean) for x, y in points) / sxx
    residual = sum((y - y_mean - slope * (x - x_mean)) ** 2 for x, y in points)
    span = xs[-1] - xs[0]
    change = slope * span
    result = _judge(change, span * math.sqrt(residual / (len(points) - 2) / sxx), minimum, unit, span_days=span)
    if result.status != Status.ADEQUATE:
        return result
    robust = _theil_sen(xs, ys) * span
    result.details["robust_change"] = round(robust, 4)
    if _reaches(math.copysign(1.0, change) * robust, minimum):
        return result
    return _result(
        Status.WEAK,
        FEW_POINTS,
        explanation=f"The fitted change reaches the minimum, but the robust estimate ({robust:+.3g} {unit}) does not.",
        **{k: v for k, v in result.details.items() if k != "explanation"},
    )


def evaluate_period_difference(
    metric: str, period_a: Sequence[float | None], period_b: Sequence[float | None]
) -> DimensionResult:
    """Difference between the period means (a minus b)."""
    threshold = _minimum(metric)
    if threshold is None:
        return _no_threshold(metric)
    a = [v for v in period_a if v is not None and math.isfinite(v)]
    b = [v for v in period_b if v is not None and math.isfinite(v)]
    if len(a) < 2 or len(b) < 2:
        return _result(Status.NOT_ASSESSED, TOO_FEW, explanation="Each period needs at least two observations.")
    standard_error = math.sqrt(statistics.variance(a) / len(a) + statistics.variance(b) / len(b))
    return _judge(statistics.fmean(a) - statistics.fmean(b), standard_error, *threshold)
