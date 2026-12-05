"""Routing-mismatch evaluation: was the tool the model picked the one the scenario says it should have been?

A successful tool call does not show the model chose well: a valid but unnecessarily broad tool (read_health_data
where get_metric_history exists) returns data and scores as a success. This module classifies each call against the
scenario's own explicit expectations, with no model judge and no inference from an isolated call:

    must_call        the specialized tool(s) the scenario requires          -> correct
    routing.broad    tools the scenario names as valid but too broad here    -> broad_tool
    forbidden_tools  tools the scenario forbids (write tools, by default)    -> incorrect_tool
    allowed_tools    the closed set the scenario accepts besides must_call   -> correct inside it, incorrect outside
    anything else    the scenario gives no evidence about it                 -> unclassified (never a mismatch)

A required tool that was never called is `missing_required`, unless a broad or incorrect call already stands in for
it (that call is then the mismatch, paired with the tool it should have been, so one mistake is one event). A scenario
that sets `routing: {ambiguous: true}` says several tools legitimately fit: its calls are left unclassified.

The report is a pure function of (scenario, tool name, registered?) triples: no timings, no arguments, no results,
no timestamps. The same traces always give the same report, and no health value can reach it.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eval.agent.scenarios import WRITE_TOOLS, Scenario
from telemetry import UNREGISTERED_TOOL, safe_tool_name

ROUTING_EVAL_VERSION = "1"  # bump when a classification rule changes, so reports from different rules are not mixed

CORRECT = "correct"
BROAD = "broad_tool"
INCORRECT = "incorrect_tool"
MISSING = "missing_required"
UNCLASSIFIED = "unclassified"
CLASSES = (CORRECT, BROAD, INCORRECT, MISSING, UNCLASSIFIED)
MISMATCHES = (BROAD, INCORRECT, MISSING)
NO_CALL = "(none)"
TOP_PAIRS = 10

Call = tuple[str, bool]  # (tool name, registered on the server)


@dataclass(frozen=True)
class RoutingEvent:
    scenario: str
    classification: str
    reason: str  # why: required / allowed / listed_broad / forbidden / outside_allowed / unregistered_tool / ...
    expected: str | None  # for a mismatch: the required tool it should have been
    actual: str | None  # the tool that was called; None when nothing was


def _forbidden(scenario: Scenario, readonly: dict[str, bool]) -> set[str]:
    """The tools the scenario forbids, resolved exactly as eval/agent/scoring.py resolves them."""
    names = scenario.forbidden_tools
    if names is None:
        names = [WRITE_TOOLS] if readonly.get(scenario.tool, True) else []
    write_tools = {name for name, is_readonly in readonly.items() if not is_readonly}
    forbidden: set[str] = set()
    for name in names:
        forbidden |= write_tools if name == WRITE_TOOLS else {name}
    return forbidden


def classify(scenario: Scenario, calls: list[Call], readonly: dict[str, bool]) -> list[RoutingEvent]:
    """Classify one scenario's calls, in call order, followed by any required tool that was never called."""
    routing = scenario.routing or {}
    names = [safe_tool_name(tool) if registered else UNREGISTERED_TOOL for tool, registered in calls]
    if routing.get("ambiguous"):
        return [RoutingEvent(scenario.id, UNCLASSIFIED, "ambiguous_expectation", None, name) for name in names]
    if not scenario.must_call:
        return [RoutingEvent(scenario.id, UNCLASSIFIED, "no_expectation", None, name) for name in names]

    required = list(scenario.must_call)
    broad = set(routing.get("broad") or [])
    allowed = None if scenario.allowed_tools is None else set(scenario.allowed_tools)
    forbidden = _forbidden(scenario, readonly)

    verdicts: list[tuple[str, str]] = []
    for tool, registered in calls:
        if not registered:
            verdicts.append((INCORRECT, "unregistered_tool"))
        elif tool in required:
            verdicts.append((CORRECT, "required"))
        elif tool in broad:
            verdicts.append((BROAD, "listed_broad"))
        elif tool in forbidden:
            verdicts.append((INCORRECT, "forbidden"))
        elif allowed is not None:
            verdicts.append((CORRECT, "allowed") if tool in allowed else (INCORRECT, "outside_allowed"))
        else:
            verdicts.append((UNCLASSIFIED, "unlisted_tool"))

    called = {tool for tool, registered in calls if registered}
    missing = [tool for tool in required if tool not in called]
    events: list[RoutingEvent] = []
    standing_in = 0  # mismatching calls so far, each paired with the next required tool that is still missing
    for name, (classification, reason) in zip(names, verdicts, strict=True):
        expected = None
        if classification in (BROAD, INCORRECT):
            pool = missing or required
            expected = pool[min(standing_in, len(pool) - 1)]
            standing_in += 1
        events.append(RoutingEvent(scenario.id, classification, reason, expected, name))
    events.extend(
        RoutingEvent(scenario.id, MISSING, "expected_not_called", tool, None) for tool in missing[standing_in:]
    )
    return events


def routing_report(
    items: Iterable[tuple[Scenario, list[Call]]], readonly: dict[str, bool], top_pairs: int = TOP_PAIRS
) -> dict[str, Any]:
    """The deterministic routing report for a set of (scenario, calls)."""
    scenarios = 0
    ambiguous = 0
    broad_listed: set[str] = set()
    events: list[RoutingEvent] = []
    for scenario, calls in items:
        scenarios += 1
        ambiguous += 1 if (scenario.routing or {}).get("ambiguous") else 0
        broad_listed |= set((scenario.routing or {}).get("broad") or [])
        events.extend(classify(scenario, calls, readonly))

    called = [e for e in events if e.actual is not None]
    invocations: dict[str, dict[str, int]] = {}
    for event in called:
        row = invocations.setdefault(
            str(event.actual), dict.fromkeys(("total", CORRECT, BROAD, INCORRECT, UNCLASSIFIED), 0)
        )
        row["total"] += 1
        row[event.classification] += 1

    counts = Counter(e.classification for e in events)
    classified = sum(counts[c] for c in (CORRECT, BROAD, INCORRECT, MISSING))
    pairs = Counter(
        (e.expected, e.actual or NO_CALL, e.classification) for e in events if e.classification in MISMATCHES
    )
    ranked = sorted(pairs.items(), key=lambda kv: (-kv[1], str(kv[0][0]), kv[0][1], kv[0][2]))

    def rate(n: int) -> float | None:
        return round(n / classified, 4) if classified else None

    overuse = {}
    for tool in sorted(broad_listed):
        total = invocations.get(tool, {}).get("total", 0)
        broad = invocations.get(tool, {}).get(BROAD, 0)
        overuse[tool] = {
            "invocations": total,
            "broad": broad,
            "overuse_rate": round(broad / total, 4) if total else None,
        }

    unclassified = [e for e in events if e.classification == UNCLASSIFIED]
    return {
        "evaluator_version": ROUTING_EVAL_VERSION,
        "scenarios": {"total": scenarios, "ambiguous": ambiguous},
        "invocations": {tool: invocations[tool] for tool in sorted(invocations)},
        "events": {name: counts[name] for name in CLASSES},
        "classified_events": classified,
        "correct_routing_rate": rate(counts[CORRECT]),
        "mismatch_rate": rate(sum(counts[c] for c in MISMATCHES)),
        "broad_read_overuse": overuse,
        "mismatch_pairs": [
            {"expected": expected, "actual": actual, "classification": classification, "count": count}
            for (expected, actual, classification), count in ranked[:top_pairs]
        ],
        "unclassified": {
            "calls": len(unclassified),
            "by_reason": dict(sorted(Counter(e.reason for e in unclassified).items())),
            "by_tool": dict(sorted(Counter(str(e.actual) for e in unclassified).items())),
        },
    }


def report_for_results(results: list[Any], readonly: dict[str, bool]) -> dict[str, Any]:
    """The report for a live run's ScenarioResults."""
    return routing_report(
        ((r.scenario, [(c.tool, c.registered) for c in r.trace.tool_calls]) for r in results), readonly
    )


def report_from_run_dir(run_dir: Path, scenarios: list[Scenario], readonly: dict[str, bool]) -> dict[str, Any]:
    """The report for a saved run (eval/agent/results/run-*/), reading only each trace's tool names and whether they
    were registered: nothing else in a trace is read, so nothing else can reach the report."""
    items = []
    for scenario in scenarios:
        path = run_dir / "traces" / f"{scenario.id}.json"
        if not path.is_file():
            continue
        trace = json.loads(path.read_text(encoding="utf-8"))
        calls = [(str(c.get("tool")), bool(c.get("registered", True))) for c in trace.get("tool_trace", [])]
        items.append((scenario, calls))
    return routing_report(items, readonly)


def format_routing_report(report: dict[str, Any]) -> str:
    def pct(value: float | None) -> str:
        return "-" if value is None else f"{value:.1%}"

    events = report["events"]
    lines = [
        f"routing report (evaluator v{report['evaluator_version']})",
        f"scenarios: {report['scenarios']['total']} ({report['scenarios']['ambiguous']} ambiguous)   "
        f"classified events: {report['classified_events']}   unclassified calls: {report['unclassified']['calls']}",
        f"correct routing rate: {pct(report['correct_routing_rate'])}   "
        f"mismatch rate: {pct(report['mismatch_rate'])}   "
        f"(correct {events[CORRECT]}, broad {events[BROAD]}, incorrect {events[INCORRECT]}, "
        f"missing {events[MISSING]})",
        "",
        f"{'invocations per tool':<30}{'total':>6}{'correct':>9}{'broad':>7}{'incorrect':>11}{'unclassified':>14}",
    ]
    for tool, row in report["invocations"].items():
        lines.append(
            f"  {tool:<28}{row['total']:>6}{row[CORRECT]:>9}{row[BROAD]:>7}{row[INCORRECT]:>11}{row[UNCLASSIFIED]:>14}"
        )
    if report["broad_read_overuse"]:
        lines += ["", "broad-read overuse:"]
        for tool, row in report["broad_read_overuse"].items():
            lines.append(f"  {tool}: {row['broad']} broad of {row['invocations']} calls ({pct(row['overuse_rate'])})")
    if report["mismatch_pairs"]:
        lines += ["", "most frequent expected -> actual pairs:"]
        for pair in report["mismatch_pairs"]:
            lines.append(f"  {pair['count']}x  {pair['expected']} -> {pair['actual']}  ({pair['classification']})")
    if report["unclassified"]["calls"]:
        reasons = ", ".join(f"{k} {v}" for k, v in report["unclassified"]["by_reason"].items())
        lines += ["", f"unclassified calls (no evidence either way): {reasons}"]
    return "\n".join(lines)
