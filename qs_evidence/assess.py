"""Assessment orchestration: one call per analysis.

registry policy -> every applicable evaluator -> EvidenceProfile -> weakest-link resolver -> ClaimDecision.

Framework-free like the evaluators: inputs are (day, value) pairs (e.g. analytics.Point tuples) plus the date
range the analysis covered. Dimensions the registry lists for an analysis but that have no evaluator yet are
emitted explicitly as NOT_ASSESSED (never silently adequate), so the resolver caps the claim and the profile
says why.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from typing import Any

from .missingness import evaluate_missingness
from .models import TIER_RANK, ClaimDecision, Dimension, DimensionResult, EvidenceProfile, Status
from .practical import evaluate_period_difference, evaluate_trend_magnitude
from .provenance import DEVICE_FILTER_NO_UPGRADE, SourceSummary, evaluate_provenance
from .registry import AnalysisSpec, load_registry
from .resolver import resolve
from .sample import (
    evaluate_anomaly,
    evaluate_baseline,
    evaluate_correlation,
    evaluate_trend,
    evaluate_window_comparison,
)
from .temporal import evaluate_temporal

NOT_IMPLEMENTED = "evaluator_not_implemented"

# Severity used only to pick which per-window result represents a dimension. NOT_ASSESSED outranks ADEQUATE:
# unknown must never look better than known-good.
_SEVERITY = {
    Status.ADEQUATE: 0,
    Status.NEGLIGIBLE: 0,
    Status.NOT_ASSESSED: 1,
    Status.WEAK: 2,
    Status.CONCERN: 3,
    Status.BLOCKING: 4,
}


@dataclass(frozen=True)
class Assessment:
    profile: EvidenceProfile
    decision: ClaimDecision


@lru_cache(maxsize=1)
def _registry() -> dict[str, AnalysisSpec]:
    return load_registry()


def _thresholds(spec: AnalysisSpec) -> dict[str, Any]:
    t = dict(spec.thresholds)
    # The registry names this per-window; the missingness evaluator names it overall.
    if "min_coverage_per_window" in t:
        t.setdefault("min_overall_coverage", t["min_coverage_per_window"])
    return t


def align(points: Iterable[tuple[date, float]], start: date, end: date) -> list[float | None]:
    """Daily-aligned values over [start, end] inclusive; None = no (finite) observation that day."""
    n = max((end - start).days + 1, 0)
    out: list[float | None] = [None] * n
    for day, value in points:
        i = (day - start).days
        if 0 <= i < n and value is not None and math.isfinite(value):
            out[i] = float(value)
    return out


def _days(start: date, n: int) -> list[date]:
    return [start + timedelta(days=i) for i in range(n)]


# Other metrics' (day, value) points, against which a metric's missing days are tested.
Covariates = Mapping[str, Sequence[tuple[date, float]]]


def _missingness(
    metric: str,
    values: Sequence[float | None],
    start: date,
    end: date,
    covariates: Covariates | None,
    thresholds: dict[str, Any],
) -> DimensionResult:
    aligned = {name: align(pts, start, end) for name, pts in (covariates or {}).items() if name != metric}
    return evaluate_missingness(values, aligned, thresholds)


def _not_assessed(dim: Dimension) -> DimensionResult:
    return DimensionResult(dimension=dim, status=Status.NOT_ASSESSED, reason_codes=[NOT_IMPLEMENTED])


def _worst(dim: Dimension, named: dict[str, DimensionResult]) -> DimensionResult:
    """Combine per-window results for one dimension: the worst window decides; every window is kept in details."""
    worst = max(named.values(), key=lambda r: _SEVERITY[r.status])
    codes: list[str] = []
    for r in named.values():
        if r.status != Status.ADEQUATE:
            codes += [c for c in r.reason_codes if c not in codes]
    return DimensionResult(
        dimension=dim,
        status=worst.status,
        reason_codes=codes,
        can_block=worst.can_block,
        details={"windows": {k: {"status": r.status.value, **r.details} for k, r in named.items()}},
    )


def _finish(
    analysis: str, metric: str, effect: dict[str, Any] | None, evaluated: dict[Dimension, DimensionResult]
) -> Assessment:
    spec = _registry()[analysis]
    dims = [evaluated.get(d) or _not_assessed(d) for d in Dimension if d in spec.dimensions]
    profile = EvidenceProfile(metric=metric, analysis=analysis, effect=effect or {}, dimensions=dims)
    return Assessment(profile=profile, decision=resolve(profile, spec))


def assess_trend(
    metric: str,
    points: Iterable[tuple[date, float]],
    start: date,
    end: date,
    effect: dict[str, Any] | None = None,
    provenance: SourceSummary | None = None,
    covariates: Covariates | None = None,
) -> Assessment:
    t = _thresholds(_registry()["trend"])
    values = align(points, start, end)
    return _finish(
        "trend",
        metric,
        effect,
        {
            Dimension.SAMPLE: evaluate_trend(_days(start, len(values)), values, t),
            Dimension.TEMPORAL: evaluate_temporal(values, start, t),
            Dimension.MISSINGNESS: _missingness(metric, values, start, end, covariates, t),
            Dimension.PRACTICAL: evaluate_trend_magnitude(metric, values),
            Dimension.PROVENANCE: evaluate_provenance({"window": provenance}),
        },
    )


def assess_window_comparison(
    metric: str,
    points_a: Iterable[tuple[date, float]],
    range_a: tuple[date, date],
    points_b: Iterable[tuple[date, float]],
    range_b: tuple[date, date],
    effect: dict[str, Any] | None = None,
    provenance_a: SourceSummary | None = None,
    provenance_b: SourceSummary | None = None,
    covariates: Covariates | None = None,
) -> Assessment:
    """Period A is the later/"current" window, period B the baseline it is measured against."""
    t = _thresholds(_registry()["window_comparison"])
    a, b = align(points_a, *range_a), align(points_b, *range_b)
    return _finish(
        "window_comparison",
        metric,
        effect,
        {
            Dimension.SAMPLE: evaluate_window_comparison(a, b, baseline=b, thresholds=t),
            Dimension.TEMPORAL: _worst(
                Dimension.TEMPORAL,
                {"period_a": evaluate_temporal(a, range_a[0], t), "period_b": evaluate_temporal(b, range_b[0], t)},
            ),
            Dimension.MISSINGNESS: _worst(
                Dimension.MISSINGNESS,
                {
                    "period_a": _missingness(metric, a, *range_a, covariates, t),
                    "period_b": _missingness(metric, b, *range_b, covariates, t),
                },
            ),
            Dimension.PRACTICAL: evaluate_period_difference(metric, a, b),
            Dimension.PROVENANCE: evaluate_provenance(
                {"period_a": provenance_a, "period_b": provenance_b}, same_metric=True
            ),
        },
    )


def _lag1(xs: Sequence[float | None]) -> float | None:
    pairs = [(p, q) for p, q in zip(xs, xs[1:], strict=False) if p is not None and q is not None]
    if len(pairs) < 5:
        return None
    try:
        return statistics.correlation(*zip(*pairs, strict=True))
    except statistics.StatisticsError:  # constant series
        return None


def lag1_n_eff(x: Sequence[float | None], y: Sequence[float | None], n_paired: int) -> float | None:
    """Approximate effective sample size, n * (1 - rx*ry) / (1 + rx*ry) with lag-1 autocorrelations.

    An estimate, so it is only ever handed to the sample evaluator as a diagnostic (can_block=False).
    Returns None when it cannot be estimated.
    """
    rx, ry = _lag1(x), _lag1(y)
    if rx is None or ry is None:
        return None
    prod = rx * ry
    if 1 + prod <= 1e-9:
        return float(n_paired)
    return min(float(n_paired), n_paired * (1 - prod) / (1 + prod))


def assess_correlation(
    metric_a: str,
    points_a: Iterable[tuple[date, float]],
    metric_b: str,
    points_b: Iterable[tuple[date, float]],
    start: date,
    end: date,
    lag_days: int = 0,
    effect: dict[str, Any] | None = None,
    provenance_a: SourceSummary | None = None,
    provenance_b: SourceSummary | None = None,
    covariates: Covariates | None = None,
) -> Assessment:
    """Judged on complete pairs, not per series. b is shifted so a[day] pairs with b[day + lag_days].

    Missingness is assessed per source series (metric_a, metric_b), not on the joined pairs: a series can
    be sparse in a way that doesn't show up in the paired count alone (e.g. clustered gaps that happen to
    fall outside the overlap so far, but would bite under a wider window or a different lag). The worse of
    the two series decides the dimension; both are kept in details (see _worst).
    """
    t = _thresholds(_registry()["correlation"])
    x = align(points_a, start, end)
    y = align(points_b, start + timedelta(days=lag_days), end + timedelta(days=lag_days))
    paired = [p if p is not None and q is not None else None for p, q in zip(x, y, strict=True)]
    n_paired = sum(v is not None for v in paired)
    n_eff = lag1_n_eff(x, y, n_paired) if n_paired else None
    return _finish(
        "correlation",
        f"{metric_a}~{metric_b}",
        effect,
        {
            Dimension.SAMPLE: evaluate_correlation(x, y, n_eff=n_eff, thresholds=t),
            Dimension.TEMPORAL: evaluate_temporal(paired, start, t),
            Dimension.MISSINGNESS: _worst(
                Dimension.MISSINGNESS,
                {
                    "metric_a": _missingness(metric_a, x, start, end, covariates, t),
                    "metric_b": _missingness(
                        metric_b,
                        y,
                        start + timedelta(days=lag_days),
                        end + timedelta(days=lag_days),
                        covariates,
                        t,
                    ),
                },
            ),
            Dimension.PROVENANCE: evaluate_provenance({"metric_a": provenance_a, "metric_b": provenance_b}),
        },
    )


def assess_anomaly(
    metric: str,
    points: Iterable[tuple[date, float]],
    start: date,
    end: date,
    effect: dict[str, Any] | None = None,
    provenance: SourceSummary | None = None,
) -> Assessment:
    """The window is its own baseline, which is how analytics.detect_anomalies scores it."""
    t = _thresholds(_registry()["anomaly"])
    values = align(points, start, end)
    return _finish(
        "anomaly",
        metric,
        effect,
        {
            Dimension.SAMPLE: evaluate_anomaly(values, t),
            Dimension.TEMPORAL: evaluate_temporal(values, start, t),
            Dimension.PROVENANCE: evaluate_provenance({"window": provenance}),
        },
    )


def assess_baseline(
    metric: str,
    points: Iterable[tuple[date, float]],
    start: date,
    end: date,
    effect: dict[str, Any] | None = None,
    provenance: SourceSummary | None = None,
    covariates: Covariates | None = None,
) -> Assessment:
    """A "what's normal" claim over the window: sample adequacy, temporal spread and missingness."""
    t = _thresholds(_registry()["baseline"])
    values = align(points, start, end)
    return _finish(
        "baseline",
        metric,
        effect,
        {
            Dimension.SAMPLE: evaluate_baseline(values, t),
            Dimension.TEMPORAL: evaluate_temporal(values, start, t),
            Dimension.MISSINGNESS: _missingness(metric, values, start, end, covariates, t),
            Dimension.PROVENANCE: evaluate_provenance({"window": provenance}),
        },
    )


def cap_filtered(filtered: Assessment, unfiltered: Assessment) -> Assessment:
    """Keep a device-filtered claim from outranking the same claim without the filter. The cap is recorded in
    the provenance dimension and re-resolved, so the decision still follows from its profile."""
    if TIER_RANK[filtered.decision.tier] <= TIER_RANK[unfiltered.decision.tier]:
        return filtered
    dims = []
    for dim in filtered.profile.dimensions:
        if dim.dimension == Dimension.PROVENANCE:
            dim = dim.model_copy(
                update={
                    "status": Status.WEAK,
                    "reason_codes": [*dim.reason_codes, DEVICE_FILTER_NO_UPGRADE],
                    "details": {**dim.details, "unfiltered_limiting_factors": unfiltered.decision.limiting_factors},
                }
            )
        dims.append(dim)
    profile = filtered.profile.model_copy(update={"dimensions": dims})
    return Assessment(profile=profile, decision=resolve(profile, _registry()[profile.analysis]))
