"""
Tests for scripts/benchmark_retrieval.py: the percentile/latency statistics and
the SQLite ground-truth comparison it reports on, plus one small end-to-end run
(a real stdio server session against a temporary --demo database) to show the
report is produced and passes on an unmodified server.
"""

import json
import random
import statistics
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from scripts.benchmark_retrieval import (  # noqa: E402
    JSON_REPORT_NAME,
    MARKDOWN_REPORT_NAME,
    build_server_env,
    choose_window,
    compare_rows,
    evaluate_response,
    main,
    metrics_to_compare,
    percentile,
    pivot_ground_truth,
    summarize_latencies,
    values_equal,
)

# ---------------------------------------------------------------------------
# percentile / summarize_latencies
# ---------------------------------------------------------------------------


def test_percentile_known_values():
    values = list(range(1, 11))  # 1..10
    assert percentile(values, 0) == 1
    assert percentile(values, 100) == 10
    assert percentile(values, 50) == pytest.approx(5.5)
    assert percentile(values, 95) == pytest.approx(9.55)


def test_percentile_of_1_to_100():
    values = list(range(1, 101))
    assert percentile(values, 50) == pytest.approx(50.5)
    assert percentile(values, 95) == pytest.approx(95.05)


def test_percentile_matches_statistics_quantiles_inclusive():
    rng = random.Random(7)
    values = [rng.uniform(5, 50) for _ in range(100)]
    cuts = statistics.quantiles(values, n=100, method="inclusive")  # cuts[k-1] is the k-th percentile
    assert percentile(values, 50) == pytest.approx(cuts[49])
    assert percentile(values, 95) == pytest.approx(cuts[94])
    assert percentile(values, 50) == pytest.approx(statistics.median(values))


def test_percentile_ignores_input_order():
    values = [9.0, 1.0, 5.0, 3.0, 7.0]
    assert percentile(values, 95) == percentile(sorted(values), 95) == pytest.approx(8.6)


def test_percentile_single_value():
    assert percentile([4.2], 0) == percentile([4.2], 50) == percentile([4.2], 95) == 4.2


@pytest.mark.parametrize("pct", [-0.1, 100.1, float("nan")])
def test_percentile_rejects_out_of_range_pct(pct):
    with pytest.raises(ValueError):
        percentile([1.0, 2.0], pct)


def test_percentile_rejects_empty_and_nan_input():
    with pytest.raises(ValueError):
        percentile([], 50)
    with pytest.raises(ValueError):
        percentile([1.0, float("nan")], 50)


def test_summarize_latencies_values():
    summary = summarize_latencies([40.0, 10.0, 30.0, 20.0])
    assert summary == {
        "n": 4,
        "min_ms": 10.0,
        "max_ms": 40.0,
        "mean_ms": 25.0,
        "median_ms": 25.0,
        "p95_ms": 38.5,
        "stdev_ms": round(statistics.stdev([10, 20, 30, 40]), 3),
    }


def test_summarize_latencies_empty_reports_nothing_invented():
    summary = summarize_latencies([])
    assert summary["n"] == 0
    assert all(v is None for k, v in summary.items() if k != "n")


def test_summarize_latencies_single_value_has_no_stdev():
    summary = summarize_latencies([3.0])
    assert summary["median_ms"] == summary["p95_ms"] == 3.0
    assert summary["stdev_ms"] is None


# ---------------------------------------------------------------------------
# values_equal / compare_rows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expected", "actual", "equal"),
    [
        (7.0, 7, True),  # REAL in SQLite vs int in the tool schema: serialization only
        (6000.0, 6000, True),
        (None, None, True),
        (7.0, 7.1, False),
        (61.5, 62, False),  # rounding is a real difference, not normalized away
        (None, 0, False),
        (0.0, None, False),
        (1.0, True, False),  # a bool is not a number
        ("7", 7, False),
    ],
)
def test_values_equal(expected, actual, equal):
    assert values_equal(expected, actual) is equal


METRICS = ["resting_heart_rate", "sleep_hours", "steps", "weight_kg"]
START, END = "2026-03-01", "2026-03-03"


def _truth():
    return pivot_ground_truth(
        [
            ("2026-03-01", "resting_heart_rate", 60.0),
            ("2026-03-01", "sleep_hours", 7.5),
            ("2026-03-01", "steps", 8000.0),
            ("2026-03-01", "weight_kg", 77.1),
            ("2026-03-02", "resting_heart_rate", 58.0),
            ("2026-03-02", "sleep_hours", 6.9),
            ("2026-03-02", "steps", 10000.0),
            # 2026-03-02 has no weight_kg: the response must say null
            ("2026-03-03", "resting_heart_rate", 61.0),
            ("2026-03-03", "sleep_hours", 8.0),
            ("2026-03-03", "steps", 4000.0),
            ("2026-03-03", "weight_kg", 77.0),
        ]
    )


def _response():
    return [
        {"date": "2026-03-01", "resting_heart_rate": 60, "sleep_hours": 7.5, "steps": 8000, "weight_kg": 77.1},
        {"date": "2026-03-02", "resting_heart_rate": 58, "sleep_hours": 6.9, "steps": 10000, "weight_kg": None},
        {"date": "2026-03-03", "resting_heart_rate": 61, "sleep_hours": 8.0, "steps": 4000, "weight_kg": 77.0},
    ]


def test_compare_rows_exact_match_passes():
    result = compare_rows(_response(), _truth(), START, END, METRICS)
    assert result["passed"] is True
    assert result["exact_matches"] == 3
    assert result["record_counts"] == {"expected": 3, "returned": 3}
    assert result["value_mismatches"] == []
    weight = result["per_metric"]["weight_kg"]
    assert weight == {"compared": 3, "matched": 3, "expected_values": 2, "expected_nulls": 1, "nulls_matched": 1}
    assert result["per_metric"]["sleep_hours"]["matched"] == 3
    assert result["per_metric"]["resting_heart_rate"]["matched"] == 3


def test_compare_rows_reports_missing_record():
    rows = _response()[:2]
    result = compare_rows(rows, _truth(), START, END, METRICS)
    assert result["passed"] is False
    assert result["missing_records"] == ["2026-03-03"]
    assert result["record_counts"] == {"expected": 3, "returned": 2}


def test_compare_rows_reports_unexpected_record_inside_range():
    truth = _truth()
    del truth["2026-03-02"]  # the database has nothing that day, but the tool returns a row
    result = compare_rows(_response(), truth, START, END, METRICS)
    assert result["passed"] is False
    assert result["unexpected_records"] == ["2026-03-02"]
    assert result["out_of_range_dates"] == []


def test_compare_rows_reports_out_of_range_inclusion():
    rows = [*_response(), {"date": "2026-03-04", "steps": 1}]
    result = compare_rows(rows, _truth(), START, END, METRICS)
    assert result["passed"] is False
    assert result["out_of_range_dates"] == ["2026-03-04"]
    assert result["unexpected_records"] == ["2026-03-04"]


def test_compare_rows_reports_sleep_and_rhr_value_mismatches():
    rows = _response()
    rows[0]["sleep_hours"] = 7.4
    rows[1]["resting_heart_rate"] = 58.5
    result = compare_rows(rows, _truth(), START, END, METRICS)
    assert result["passed"] is False
    assert result["exact_matches"] == 1
    kinds = {(m["date"], m["metric"]): m["kind"] for m in result["value_mismatches"]}
    assert kinds == {
        ("2026-03-01", "sleep_hours"): "value_differs",
        ("2026-03-02", "resting_heart_rate"): "value_differs",
    }
    assert result["per_metric"]["sleep_hours"]["matched"] == 2


def test_compare_rows_does_not_normalize_away_missing_values():
    rows = _response()
    rows[0]["sleep_hours"] = None  # the database has 7.5
    rows[1]["weight_kg"] = 77.0  # the database has nothing
    result = compare_rows(rows, _truth(), START, END, METRICS)
    kinds = {(m["date"], m["metric"]): m["kind"] for m in result["value_mismatches"]}
    assert kinds == {
        ("2026-03-01", "sleep_hours"): "expected_value_got_null",
        ("2026-03-02", "weight_kg"): "expected_null_got_value",
    }
    assert result["per_metric"]["weight_kg"]["nulls_matched"] == 0


def test_compare_rows_treats_an_absent_field_as_a_mismatch():
    rows = _response()
    del rows[1]["weight_kg"]  # null in the database, but the field is missing rather than null
    result = compare_rows(rows, _truth(), START, END, METRICS)
    assert result["passed"] is False
    assert result["value_mismatches"][0]["kind"] == "field_absent"


def test_compare_rows_reports_duplicate_dates_and_malformed_rows():
    rows = [*_response(), dict(_response()[0]), {"steps": 5}, "not a row"]
    result = compare_rows(rows, _truth(), START, END, METRICS)
    assert result["passed"] is False
    assert result["duplicate_dates"] == ["2026-03-01"]
    assert result["malformed_rows"] == 2


def test_compare_rows_reports_unexpected_field():
    rows = _response()
    rows[0]["secret"] = 1
    result = compare_rows(rows, _truth(), START, END, METRICS)
    assert result["passed"] is False
    assert result["value_mismatches"] == [
        {"date": "2026-03-01", "metric": "secret", "expected": None, "actual": 1, "kind": "unexpected_field"}
    ]


def test_pivot_ground_truth_rejects_duplicates():
    with pytest.raises(ValueError):
        pivot_ground_truth([("2026-03-01", "steps", 1.0), ("2026-03-01", "steps", 2.0)])


def test_metrics_to_compare_includes_nullable_response_columns():
    response = SimpleNamespace(structured_content={"rows": [{"date": "2026-03-01", "steps": 1, "hrv_ms": None}]})
    assert metrics_to_compare({"2026-03-01": {"steps": 1.0}}, response) == ["hrv_ms", "steps"]


def _fake_response(rows, *, start=START, end=END, truncated=False, days=3, text=None):
    structured = {
        "range": {"start_date": start, "end_date": end},
        "rows": rows,
        "truncated": truncated,
        "summary": {"days_with_data": days},
    }
    payload = json.dumps(structured) if text is None else text
    return SimpleNamespace(structured_content=structured, content=[SimpleNamespace(text=payload)], is_error=False)


def test_evaluate_response_passes_on_a_correct_result():
    assert evaluate_response(_fake_response(_response()), _truth(), START, END, METRICS)["passed"] is True


@pytest.mark.parametrize(
    ("kwargs", "failed_check"),
    [
        ({"end": "2026-03-04"}, "range_echoes_request"),
        ({"truncated": True}, "not_truncated"),
        ({"days": 2}, "summary_days_with_data_matches"),
        ({"text": "{}"}, "text_content_equals_structured_content"),
    ],
)
def test_evaluate_response_checks_the_result_envelope(kwargs, failed_check):
    result = evaluate_response(_fake_response(_response(), **kwargs), _truth(), START, END, METRICS)
    assert result["passed"] is False
    assert result["envelope_checks"][failed_check] is False


def test_evaluate_response_without_structured_content_fails():
    response = SimpleNamespace(structured_content=None, content=[], is_error=False)
    assert evaluate_response(response, _truth(), START, END, METRICS)["passed"] is False


# ---------------------------------------------------------------------------
# Window selection and isolation
# ---------------------------------------------------------------------------


def test_choose_window_is_centred_with_data_outside_both_ends():
    first, last = date(2026, 10, 19), date(2026, 12, 17)  # 60 days, as --demo seeds
    start, end = choose_window(first, last)
    assert (end - start).days + 1 == 30
    assert start == date(2026, 11, 3)
    assert start > first and end < last


def test_choose_window_needs_a_day_outside_each_end():
    assert choose_window(date(2026, 1, 1), date(2026, 2, 1)) == (date(2026, 1, 2), date(2026, 1, 31))  # 32 days
    with pytest.raises(ValueError):
        choose_window(date(2026, 1, 1), date(2026, 1, 31))  # 31 days


def test_server_env_does_not_inherit_settings_that_change_results(monkeypatch, tmp_path):
    for name in ("HEALTH_PRIVATE_FIELDS", "HEALTH_DB_PASSPHRASE", "QS_TOOL_TELEMETRY_PATH", "PORT", "FASTMCP_HOST"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("HEALTH_DB_PATH", "/somewhere/personal.db")
    env = build_server_env(tmp_path / "bench.db", None)
    assert env["HEALTH_DB_PATH"] == str(tmp_path / "bench.db")
    assert not {
        "HEALTH_PRIVATE_FIELDS",
        "HEALTH_DB_PASSPHRASE",
        "QS_TOOL_TELEMETRY_PATH",
        "PORT",
        "FASTMCP_HOST",
    } & set(env)


# ---------------------------------------------------------------------------
# End to end
# ---------------------------------------------------------------------------


def test_small_benchmark_run_writes_passing_reports(tmp_path):
    """A real (short) run: init_db.py --demo into a temp database, two stdio server
    sessions, every response checked against SQLite."""
    assert main(["--warmup", "1", "--iterations", "3", "--output-dir", str(tmp_path)]) == 0

    report = json.loads((tmp_path / JSON_REPORT_NAME).read_text(encoding="utf-8"))
    assert report["overall_pass"] is True
    assert report["errors"] == []
    assert report["fixture"]["matches_generator"] is True
    assert report["isolation"]["personal_db_untouched"] is True
    assert report["isolation"]["temp_dir_removed"] is True
    assert report["llm_end_to_end_latency"]["measured"] is False

    latency = report["mcp_tool_latency"]
    assert [c["status"] for c in latency["measured_calls"]] == ["ok"] * 3
    assert latency["evaluation"]["latency_successful_calls"]["n"] == 3
    assert len(report["instrumented_session"]["server_side_measured_ms"]) == 3

    detail = report["correctness"]["detailed_comparison"]
    assert detail["passed"] is True
    assert detail["record_counts"] == {"expected": 30, "returned": 30}
    assert report["correctness"]["responses_checked"] == report["correctness"]["responses_matching_ground_truth"] == 8

    markdown = (tmp_path / MARKDOWN_REPORT_NAME).read_text(encoding="utf-8")
    for heading in (
        "## 1. Methodology",
        "## 2. Environment",
        "## 3. Dataset",
        "## 4. Latency",
        "## 5. SQLite ground-truth comparison",
        "## 6. Errors and limitations",
    ):
        assert heading in markdown
