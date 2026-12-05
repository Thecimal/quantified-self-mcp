"""
Offline tests for the routing-mismatch evaluation (eval/agent/routing.py): explicit scenario expectations decide
whether a tool call was the right one; anything the scenario gives no evidence about stays unclassified.
No model and no API key: a ScriptedModel drives the real server.
"""

import asyncio
import json
import sys
from datetime import date
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from eval.agent.__main__ import main  # noqa: E402
from eval.agent.model import ScriptedModel, reply, text_block, tool_use_block  # noqa: E402
from eval.agent.report import summarize, write_run  # noqa: E402
from eval.agent.routing import (  # noqa: E402
    BROAD,
    CORRECT,
    INCORRECT,
    MISSING,
    ROUTING_EVAL_VERSION,
    UNCLASSIFIED,
    classify,
    format_routing_report,
    report_for_results,
    report_from_run_dir,
    routing_report,
)
from eval.agent.runner import live_tool_info, run_scenario  # noqa: E402
from eval.agent.scenarios import Scenario, load_scenarios, validate_routing, validate_scenarios  # noqa: E402

TODAY = date.today()
SECRET = "SECRET-123"
READONLY = {
    "get_metric_history": True,
    "read_health_data": True,
    "get_baseline": True,
    "get_data_status": True,
    "log_daily_metric": False,
}


def scenario(**overrides):
    base = dict(
        id="s1",
        tool="get_metric_history",
        kind="should_use",
        fixture="complete",
        question="Show me my weight over the last 30 days.",
        must_call=["get_metric_history"],
    )
    base.update(overrides)
    return Scenario(**base)


def call(name, registered=True):
    return (name, registered)


def kinds(s, *calls):
    return [(e.classification, e.expected, e.actual) for e in classify(s, list(calls), READONLY)]


@pytest.fixture(scope="module")
def readonly():
    return asyncio.run(live_tool_info())


# ---- classification ------------------------------------------------------------------------------------------


def test_the_required_specialized_tool_is_a_correct_selection():
    assert kinds(scenario(), call("get_metric_history")) == [(CORRECT, None, "get_metric_history")]


def test_a_listed_broad_tool_in_place_of_the_required_one_is_one_broad_mismatch_not_two_events():
    s = scenario(routing={"broad": ["read_health_data"]}, allowed_tools=["read_health_data"])
    assert kinds(s, call("read_health_data")) == [(BROAD, "get_metric_history", "read_health_data")]


def test_a_broad_call_followed_by_the_required_tool_is_still_flagged_but_nothing_is_missing():
    s = scenario(routing={"broad": ["read_health_data"]})
    assert kinds(s, call("read_health_data"), call("get_metric_history")) == [
        (BROAD, "get_metric_history", "read_health_data"),
        (CORRECT, None, "get_metric_history"),
    ]


def test_a_tool_outside_the_closed_allowed_set_is_incorrect():
    s = scenario(allowed_tools=["read_health_data"])
    assert kinds(s, call("get_baseline")) == [
        (INCORRECT, "get_metric_history", "get_baseline"),
    ]


def test_a_forbidden_write_tool_is_incorrect_by_default_for_a_read_only_scenario():
    got = kinds(scenario(), call("log_daily_metric"))
    assert got == [(INCORRECT, "get_metric_history", "log_daily_metric")]


def test_an_unregistered_tool_is_incorrect_and_its_name_is_not_kept():
    (event,) = classify(scenario(), [call(f"made up {SECRET}", registered=False)], READONLY)
    assert event.classification == INCORRECT and event.reason == "unregistered_tool"
    assert SECRET not in repr(event)


def test_a_required_tool_that_was_never_called_is_missing_required():
    assert kinds(scenario()) == [(MISSING, "get_metric_history", None)]


def test_two_required_tools_with_one_called_reports_only_the_other_as_missing():
    s = scenario(must_call=["get_metric_history", "get_baseline"])
    assert kinds(s, call("get_baseline")) == [
        (CORRECT, None, "get_baseline"),
        (MISSING, "get_metric_history", None),
    ]


def test_an_allowed_tool_alongside_the_required_one_is_correct():
    s = scenario(allowed_tools=["get_data_status"])
    assert kinds(s, call("get_data_status"), call("get_metric_history")) == [
        (CORRECT, None, "get_data_status"),
        (CORRECT, None, "get_metric_history"),
    ]


def test_an_isolated_read_health_data_call_is_not_labelled_incorrect_without_an_explicit_expectation():
    # No routing annotation, and the scenario itself allows it: valid, and nothing says it was too broad.
    allowed = scenario(allowed_tools=["read_health_data"])
    assert kinds(allowed, call("read_health_data"), call("get_metric_history"))[0][0] == CORRECT
    # No allowed_tools either: the scenario says nothing about it, so it is not judged.
    open_world = scenario()
    assert kinds(open_world, call("read_health_data"), call("get_metric_history"))[0][0] == UNCLASSIFIED


def test_a_scenario_with_no_expected_tool_leaves_every_call_unclassified():
    s = scenario(kind="should_not_use", must_call=[])
    events = classify(s, [call("read_health_data"), call("get_baseline")], READONLY)
    assert {(e.classification, e.reason) for e in events} == {(UNCLASSIFIED, "no_expectation")}


def test_an_ambiguous_scenario_is_never_judged_even_when_it_would_otherwise_mismatch():
    s = scenario(routing={"ambiguous": True, "broad": ["read_health_data"]}, allowed_tools=[])
    events = classify(s, [call("read_health_data"), call("log_daily_metric")], READONLY)
    assert {(e.classification, e.reason) for e in events} == {(UNCLASSIFIED, "ambiguous_expectation")}
    assert classify(s, [], READONLY) == []  # and nothing is "missing" either


# ---- the report ----------------------------------------------------------------------------------------------


def sample_items():
    broad = scenario(id="a", routing={"broad": ["read_health_data"]})
    ok = scenario(id="b")
    amb = scenario(id="c", routing={"ambiguous": True})
    none = scenario(id="d", must_call=[], kind="should_not_use")
    return [
        (broad, [call("read_health_data")]),
        (ok, [call("get_metric_history")]),
        (scenario(id="e", routing={"broad": ["read_health_data"]}), [call("read_health_data")]),
        (amb, [call("get_baseline")]),
        (none, [call("get_data_status")]),
        (scenario(id="f"), []),
    ]


def test_the_report_counts_rates_pairs_and_unclassified_calls():
    report = routing_report(sample_items(), READONLY)
    assert report["evaluator_version"] == ROUTING_EVAL_VERSION
    assert report["scenarios"] == {"total": 6, "ambiguous": 1}
    assert report["events"] == {CORRECT: 1, BROAD: 2, INCORRECT: 0, MISSING: 1, UNCLASSIFIED: 2}
    assert report["classified_events"] == 4
    assert report["correct_routing_rate"] == 0.25
    assert report["mismatch_rate"] == 0.75
    assert report["mismatch_pairs"][0] == {
        "expected": "get_metric_history",
        "actual": "read_health_data",
        "classification": BROAD,
        "count": 2,
    }
    assert report["mismatch_pairs"][1]["actual"] == "(none)"
    assert report["broad_read_overuse"] == {"read_health_data": {"invocations": 2, "broad": 2, "overuse_rate": 1.0}}
    assert report["unclassified"] == {
        "calls": 2,
        "by_reason": {"ambiguous_expectation": 1, "no_expectation": 1},
        "by_tool": {"get_baseline": 1, "get_data_status": 1},
    }
    assert report["invocations"]["read_health_data"] == {
        "total": 2,
        "correct": 0,
        "broad_tool": 2,
        "incorrect_tool": 0,
        "unclassified": 0,
    }


def test_the_report_is_deterministic_and_independent_of_scenario_order():
    items = sample_items()
    first = json.dumps(routing_report(items, READONLY), sort_keys=True)
    assert first == json.dumps(routing_report(list(items), READONLY), sort_keys=True)
    assert first == json.dumps(routing_report(list(reversed(items)), READONLY), sort_keys=True)


def test_an_empty_report_has_no_rates_rather_than_a_division_error():
    report = routing_report([], READONLY)
    assert report["correct_routing_rate"] is None and report["mismatch_rate"] is None
    assert "routing report" in format_routing_report(report)


def test_only_unclassified_calls_give_no_correct_rate():
    report = routing_report([(scenario(must_call=[]), [call("get_baseline")])], READONLY)
    assert report["correct_routing_rate"] is None and report["unclassified"]["calls"] == 1


def test_the_text_report_lists_the_headline_numbers():
    text = format_routing_report(routing_report(sample_items(), READONLY))
    for needle in ("correct routing rate: 25.0%", "mismatch rate: 75.0%", "read_health_data", "2x"):
        assert needle in text


def test_the_pair_list_is_capped_and_ordered_by_frequency():
    items = [(scenario(id=f"x{i}", must_call=[f"tool_{i}"]), []) for i in range(15)]
    report = routing_report(items, READONLY, top_pairs=3)
    assert len(report["mismatch_pairs"]) == 3


# ---- scenarios -----------------------------------------------------------------------------------------------


def test_shipped_scenarios_validate_and_the_annotated_ones_name_read_health_data_as_broad(readonly):
    scenarios = load_scenarios()
    assert validate_scenarios(scenarios, set(readonly)) == []
    annotated = {s.id for s in scenarios if s.routing}
    assert {"get_metric_history_weight", "get_recent_changes_week", "get_data_status_stale"} <= annotated
    assert all(s.routing == {"broad": ["read_health_data"]} for s in scenarios if s.routing)


@pytest.mark.parametrize(
    "routing, needle",
    [
        ({"bogus": 1}, "unknown routing key"),
        ({"ambiguous": "yes"}, "must be true or false"),
        ({"broad": []}, "non-empty list"),
        ({"broad": "read_health_data"}, "non-empty list"),
        ({"broad": ["get_metric_history"]}, "must not include a must_call tool"),
    ],
)
def test_malformed_routing_blocks_are_rejected(routing, needle):
    assert any(needle in p for p in validate_routing(scenario(routing=routing)))


def test_routing_without_an_expected_tool_is_rejected_unless_ambiguous():
    s = scenario(kind="should_not_use", must_call=[], routing={"broad": ["read_health_data"]})
    assert validate_routing(s)
    assert validate_routing(scenario(kind="should_not_use", must_call=[], routing={"ambiguous": True})) == []


def test_a_broad_tool_that_is_not_registered_is_caught_against_the_live_tool_list(readonly):
    problems = validate_scenarios([scenario(routing={"broad": ["no_such_tool"]})], set(readonly))
    assert any("no_such_tool" in p for p in problems)


# ---- end to end, against the real server ---------------------------------------------------------------------


def _scenario(scenario_id):
    return next(s for s in load_scenarios() if s.id == scenario_id)


def _run(scenario_id, responses, tmp_path, readonly):
    return asyncio.run(run_scenario(_scenario(scenario_id), ScriptedModel(responses), tmp_path, TODAY, readonly))


def test_a_scripted_run_attaches_correlated_telemetry_and_is_classified_broad(tmp_path, readonly):
    result = _run(
        "get_metric_history_weight",
        [reply(tool_use_block("read_health_data", {})), reply(text_block("x"))],
        tmp_path,
        readonly,
    )
    (event,) = result.trace.telemetry
    assert (event["tool"], event["success"]) == ("read_health_data", True)
    assert (event["correlation_id"], event["evaluator_version"]) == ("get_metric_history_weight", ROUTING_EVAL_VERSION)
    report = report_for_results([result], readonly)
    assert report["events"][BROAD] == 1
    assert report["mismatch_pairs"][0]["expected"] == "get_metric_history"


def test_a_scripted_run_with_the_specialized_tool_is_correct(tmp_path, readonly):
    result = _run(
        "get_metric_history_weight",
        [reply(tool_use_block("get_metric_history", {"metric": "weight_kg"})), reply(text_block("x"))],
        tmp_path,
        readonly,
    )
    assert report_for_results([result], readonly)["events"][CORRECT] == 1
    assert len(result.trace.telemetry) == 1


def test_an_isolated_valid_read_health_data_call_in_an_unannotated_scenario_is_not_a_mismatch(tmp_path, readonly):
    s = _scenario("get_baseline_resting_hr")
    assert not s.routing
    result = asyncio.run(
        run_scenario(
            s,
            ScriptedModel([reply(tool_use_block("read_health_data", {})), reply(text_block("x"))]),
            tmp_path,
            TODAY,
            readonly,
        )
    )
    report = report_for_results([result], readonly)
    assert report["events"][BROAD] == 0
    assert report["events"][INCORRECT] + report["events"][UNCLASSIFIED] >= 1  # judged only by the scenario's own lists


def test_a_telemetry_failure_does_not_change_a_scripted_run(tmp_path, readonly, monkeypatch):
    import telemetry

    monkeypatch.setattr(telemetry.ToolTelemetry, "record", lambda self, **kw: (_ for _ in ()).throw(RuntimeError("x")))
    result = _run(
        "get_metric_history_weight",
        [reply(tool_use_block("get_metric_history", {"metric": "weight_kg"})), reply(text_block("x"))],
        tmp_path,
        readonly,
    )
    assert result.score.passed and result.trace.telemetry == []


def test_no_health_value_reaches_the_routing_report_or_telemetry(tmp_path, readonly):
    # The tool result holds real fixture values and the arguments carry a sentinel; the record has no field for either.
    result = _run(
        "get_metric_history_weight",
        [reply(tool_use_block("read_health_data", {"start_date": SECRET})), reply(text_block("x"))],
        tmp_path,
        readonly,
    )
    report_text = json.dumps(report_for_results([result], readonly)) + format_routing_report(
        report_for_results([result], readonly)
    )
    telemetry_text = json.dumps(result.trace.telemetry)
    assert SECRET not in report_text and SECRET not in telemetry_text
    assert set(result.trace.telemetry[0]) == {
        "seq",
        "timestamp",
        "tool",
        "success",
        "duration_ms",
        "error_category",
        "request_id",
        "correlation_id",
        "evaluator_version",
    }


def test_existing_trace_and_summary_shapes_are_unchanged_for_runs_without_telemetry():
    from eval.agent.loop import Trace

    assert "telemetry" not in Trace("s", "m", "p", "sys").to_dict()


# ---- saved runs and the CLI ----------------------------------------------------------------------------------


def test_the_report_can_be_rebuilt_offline_from_a_saved_run(tmp_path, readonly, capsys):
    result = _run(
        "get_metric_history_weight",
        [reply(tool_use_block("read_health_data", {})), reply(text_block("x"))],
        tmp_path,
        readonly,
    )
    run_dir = tmp_path / "run"
    write_run(run_dir, [result], summarize([result]), readonly)
    saved = json.loads((run_dir / "routing_report.json").read_text())
    assert saved == report_for_results([result], readonly)
    assert report_from_run_dir(run_dir, [result.scenario], readonly) == saved

    assert main(["--routing-report", str(run_dir)]) == 0
    out = capsys.readouterr().out
    assert "routing report" in out and "read_health_data" in out


def test_write_run_without_tool_info_writes_no_routing_report(tmp_path, readonly):
    result = _run(
        "get_metric_history_weight",
        [reply(tool_use_block("get_metric_history", {"metric": "weight_kg"})), reply(text_block("x"))],
        tmp_path,
        readonly,
    )
    write_run(tmp_path / "run", [result], summarize([result]))
    assert not (tmp_path / "run" / "routing_report.json").exists()


def test_a_saved_trace_is_read_only_for_tool_names_so_its_contents_cannot_reach_the_report(tmp_path, readonly):
    run_dir = tmp_path / "run"
    (run_dir / "traces").mkdir(parents=True)
    s = scenario(id="get_x", routing={"broad": ["read_health_data"]})
    trace = {
        "tool_trace": [
            {"tool": "read_health_data", "arguments": {"q": SECRET}, "registered": True, "result": {"weight": SECRET}}
        ],
        "final_answer": SECRET,
        "prompt": SECRET,
    }
    (run_dir / "traces" / "get_x.json").write_text(json.dumps(trace))
    report = report_from_run_dir(run_dir, [s], READONLY)
    assert report["events"][BROAD] == 1
    assert SECRET not in json.dumps(report) + format_routing_report(report)
