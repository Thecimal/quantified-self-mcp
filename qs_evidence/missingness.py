"""Missingness evaluator: coverage, clustering (runs test), MNAR association (3-state)."""

from __future__ import annotations

import math
import random
import statistics
from collections.abc import Mapping, Sequence
from typing import Any

from .models import Dimension, DimensionResult, Status

DEFAULTS = {
    "min_overall_coverage": 0.6,
    "runs_z_threshold": -1.96,
    "mnar_min_effect_d": 0.5,
    "mnar_alpha": 0.05,
    "mnar_min_group_n": 4,
    "mnar_permutations": 2000,
}


def _runs_z(missing: Sequence[bool]) -> float | None:
    """Wald-Wolfowitz z on the missing indicator. z << 0 = fewer runs than random = clustered."""
    n1, n = sum(missing), len(missing)
    n2 = n - n1
    if n1 < 3 or n2 < 3:
        return None
    runs = 1 + sum(1 for a, b in zip(missing, missing[1:], strict=False) if a != b)
    mu = 2 * n1 * n2 / n + 1
    var = (mu - 1) * (mu - 2) / (n - 1)
    return (runs - mu) / math.sqrt(var) if var > 0 else None


def _assess_mnar(missing: Sequence[bool], cov: Sequence[float | None], t, alpha: float) -> dict[str, Any]:
    a = [c for m, c in zip(missing, cov, strict=False) if m and c is not None]
    b = [c for m, c in zip(missing, cov, strict=False) if not m and c is not None]
    k = t["mnar_min_group_n"]
    if len(a) < k or len(b) < k:
        return {"state": "not_assessed", "reason": "too_few_covariate_values"}
    sd = math.sqrt(
        ((len(a) - 1) * statistics.variance(a) + (len(b) - 1) * statistics.variance(b)) / (len(a) + len(b) - 2)
    )
    obs = statistics.fmean(a) - statistics.fmean(b)
    # No spread inside either group but different means is perfect separation, the strongest association there is.
    d = obs / sd if sd > 0 else (math.copysign(math.inf, obs) if obs else 0.0)
    std_diff = round(d, 2) if math.isfinite(d) else None
    if abs(d) < t["mnar_min_effect_d"]:  # cannot be flagged whatever p is, so skip the permutations
        return {"state": "no_association_found", "std_diff": std_diff}
    rng, pool, na, hits = random.Random(0), a + b, len(a), 0
    for _ in range(t["mnar_permutations"]):
        rng.shuffle(pool)
        if abs(statistics.fmean(pool[:na]) - statistics.fmean(pool[na:])) >= abs(obs):
            hits += 1
    p = (hits + 1) / (t["mnar_permutations"] + 1)
    return {
        "state": "association_detected" if p < alpha else "no_association_found",
        "std_diff": std_diff,
        "p_perm": round(p, 4),
    }


def evaluate_missingness(
    values: Sequence[float | None],
    covariates: Mapping[str, Sequence[float | None]] | None = None,
    thresholds: dict[str, Any] | None = None,
) -> DimensionResult:
    """`covariates` are other series, daily-aligned with `values`, that missing days are tested against.

    Finding no association does not show that data is missing at random: only the series passed in are tested.
    """
    t = {**DEFAULTS, **(thresholds or {})}
    missing = [v is None for v in values]
    coverage = 1 - sum(missing) / len(missing)
    z = _runs_z(missing)

    # Bonferroni over the covariates that can actually be tested, so adding metrics does not add false alarms.
    k = t["mnar_min_group_n"]
    testable = {}
    for name, cov in sorted((covariates or {}).items()):
        seen = [m for m, c in zip(missing, cov, strict=False) if c is not None]  # missing flag where cov is known
        if min(sum(seen), len(seen) - sum(seen)) >= k:
            testable[name] = cov
    results = {n: _assess_mnar(missing, c, t, t["mnar_alpha"] / len(testable)) for n, c in testable.items()}
    associated = {n: r for n, r in results.items() if r["state"] == "association_detected"}
    mnar: dict[str, Any]
    if associated:
        mnar = {"state": "association_detected", "tested": list(results), "associated": associated}
    elif results:
        mnar = {"state": "no_association_found", "tested": list(results)}
    else:
        reason = "too_few_covariate_values" if covariates else "no_covariate_provided"
        mnar = {"state": "not_assessed", "reason": reason}

    reasons: list[str] = []
    status = Status.ADEQUATE
    if coverage < t["min_overall_coverage"]:
        reasons.append("coverage_below_threshold")
        status = Status.WEAK
    if z is not None and z < t["runs_z_threshold"]:
        reasons.append("clustered_missing")
        status = Status.WEAK  # temporal issue, NOT mnar
    if associated:
        reasons += [f"missing_correlates_with_{name}" for name in associated]
        status = Status.CONCERN

    return DimensionResult(
        dimension=Dimension.MISSINGNESS,
        status=status,
        reason_codes=reasons,
        details={"coverage": round(coverage, 3), "runs_z": None if z is None else round(z, 2), "mnar": mnar},
    )
