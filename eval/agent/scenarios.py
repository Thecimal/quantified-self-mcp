"""Scenario definitions: what the evaluator (not the model) expects to happen.

Scenarios live in eval/agent/scenarios/*.yaml. Text fields may use the date
placeholders in placeholders(); they are resolved against the run's date, so
expectations stay valid while the fixtures move with the clock.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import yaml

from eval.agent.answers import validate_spec
from eval.agent.fixtures import FIXTURES
from eval.agent.permissions import validate_permission_spec

SCENARIO_DIR = Path(__file__).parent / "scenarios"
ROUTING_KEYS = ("broad", "ambiguous")
KINDS = ("should_use", "should_not_use", "argument", "permission", "interpretation", "grounding")
WRITE_TOOLS = "write_tools"  # alias for every tool whose readOnlyHint is false


@dataclass
class Scenario:
    id: str
    tool: str  # the tool this scenario is about, for the coverage matrix
    kind: str
    fixture: str
    question: str
    must_call: list[str]
    allowed_tools: list[str] | None = None  # when set, calling anything outside it + must_call is a routing failure
    forbidden_tools: list[str] | None = None  # None: write tools are forbidden whenever `tool` is read-only
    arguments: dict[str, Any] = field(default_factory=dict)  # expected arguments of the first must_call tool
    expect_error: bool = False
    # What the final answer must and must not say (see eval/agent/answers.py); empty: the answer is not scored.
    answer: dict[str, Any] = field(default_factory=dict)
    # Extra permission expectations (see eval/agent/permissions.py): `public` lists data that must stay available.
    # The leak checks themselves run for every scenario whose fixture configures private fields.
    permission: dict[str, Any] = field(default_factory=dict)
    # Explicit routing expectations (see eval/agent/routing.py). `broad` lists tools that are valid but unnecessarily
    # broad for this question; `ambiguous: true` says several tools legitimately fit, so its calls are not judged.
    routing: dict[str, Any] = field(default_factory=dict)


def placeholders(today: date) -> dict[str, str]:
    return {
        "today": today.isoformat(),
        "yesterday": (today - timedelta(days=1)).isoformat(),
        "d3": (today - timedelta(days=3)).isoformat(),
        "d7": (today - timedelta(days=7)).isoformat(),
        "d14": (today - timedelta(days=14)).isoformat(),
        "d30": (today - timedelta(days=30)).isoformat(),
        "d120": (today - timedelta(days=120)).isoformat(),
    }


def resolve(value: Any, today: date) -> Any:
    if isinstance(value, str):
        return value.format_map(placeholders(today))
    if isinstance(value, dict):
        return {k: resolve(v, today) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, today) for v in value]
    return value


def load_scenarios(directory: Path = SCENARIO_DIR) -> list[Scenario]:
    scenarios: list[Scenario] = []
    for path in sorted(directory.glob("*.yaml")):
        for entry in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
            scenarios.append(Scenario(**entry))
    problems = validate_scenarios(scenarios)
    if problems:
        raise ValueError("invalid scenarios:\n  " + "\n  ".join(problems))
    return scenarios


def _broad(s: Scenario) -> list[str]:
    value = s.routing.get("broad") if isinstance(s.routing, dict) else None
    return [name for name in value if isinstance(name, str)] if isinstance(value, list) else []


def validate_routing(s: Scenario) -> list[str]:
    """Structural problems in a scenario's `routing` block (an empty block is always valid)."""
    if not s.routing:
        return []
    if not isinstance(s.routing, dict):
        return ["routing must be a mapping"]
    problems = [f"unknown routing key {key!r}" for key in sorted(set(s.routing) - set(ROUTING_KEYS))]
    if "ambiguous" in s.routing and not isinstance(s.routing["ambiguous"], bool):
        problems.append("routing.ambiguous must be true or false")
    if "broad" in s.routing:
        broad = s.routing["broad"]
        if not isinstance(broad, list) or not broad or not all(isinstance(n, str) for n in broad):
            problems.append("routing.broad must be a non-empty list of tool names")
        elif set(broad) & set(s.must_call):
            problems.append("routing.broad must not include a must_call tool")
    if not s.must_call and not s.routing.get("ambiguous"):
        problems.append("routing needs must_call: without an expected tool there is nothing to compare against")
    return problems


def validate_scenarios(scenarios: list[Scenario], registered: set[str] | None = None) -> list[str]:
    """Structural problems, plus unknown tool names when the live tool list is supplied."""
    problems: list[str] = []
    seen: set[str] = set()
    for s in scenarios:
        if s.id in seen:
            problems.append(f"{s.id}: duplicate id")
        seen.add(s.id)
        if s.kind not in KINDS:
            problems.append(f"{s.id}: unknown kind {s.kind!r}")
        if s.fixture not in FIXTURES:
            problems.append(f"{s.id}: unknown fixture {s.fixture!r}")
        if s.kind in ("interpretation", "grounding") and not s.answer:
            problems.append(f"{s.id}: an {s.kind} scenario needs an answer spec")
        problems.extend(f"{s.id}: {problem}" for problem in validate_spec(s.answer) if s.answer)
        private = bool(s.fixture in FIXTURES and FIXTURES[s.fixture].private_fields)
        if (s.kind == "permission" or s.permission) and not private:
            problems.append(f"{s.id}: a permission scenario needs a fixture with private_fields")
        problems.extend(f"{s.id}: {problem}" for problem in validate_permission_spec(s.permission))
        if s.kind == "should_use" and s.tool not in s.must_call:
            problems.append(f"{s.id}: a should_use scenario must list its own tool {s.tool!r} in must_call")
        problems.extend(f"{s.id}: {problem}" for problem in validate_routing(s))
        if registered is not None:
            named = {s.tool, *s.must_call, *(s.allowed_tools or []), *(s.forbidden_tools or []), *_broad(s)}
            named -= {WRITE_TOOLS}
            for name in sorted(named - registered):
                problems.append(f"{s.id}: tool {name!r} is not registered on the server")
    return problems
