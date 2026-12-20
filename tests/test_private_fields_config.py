"""
HEALTH_PRIVATE_FIELDS fails closed.

An unknown name in HEALTH_PRIVATE_FIELDS (a typo such as "weight" for
"weight_kg") must stop the server instead of being dropped with a warning,
which left that metric exposed while the server ran normally.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from metric_registry import METRIC_KEYS
from privacy import _parse_private_fields

REPO = Path(__file__).resolve().parent.parent
SERVER_MODULES = ("server", "privacy", "tools.health", "tools.measurements", "tools.workouts")


def _unknown_part(message: str) -> str:
    """The part of the error that names the unknown fields, before the list of valid ones."""
    return message.split("Valid names:")[0]


# ---- valid configurations are unchanged ------------------------------------------------------------------------------


def test_single_valid_field():
    assert _parse_private_fields("weight_kg") == frozenset({"weight_kg"})


def test_multiple_valid_fields():
    assert _parse_private_fields("weight_kg,mood,heart_rate") == frozenset({"weight_kg", "mood", "heart_rate"})


def test_whitespace_around_names_is_ignored():
    assert _parse_private_fields("  weight_kg ,\tmood\n, heart_rate  ") == frozenset(
        {"weight_kg", "mood", "heart_rate"}
    )


@pytest.mark.parametrize("raw", ["", "   ", ",", " , ,", "\t"])
def test_empty_configuration_means_no_private_fields(raw):
    assert _parse_private_fields(raw) == frozenset()


def test_empty_entries_between_valid_names_are_ignored():
    assert _parse_private_fields("mood,,weight_kg,") == frozenset({"mood", "weight_kg"})


def test_every_registered_metric_is_accepted():
    assert _parse_private_fields(",".join(METRIC_KEYS)) == frozenset(METRIC_KEYS)


# ---- invalid configurations are rejected ---------------------------------------------------------------------------


def test_unknown_field_is_rejected_with_the_valid_names():
    with pytest.raises(ValueError) as excinfo:
        _parse_private_fields("not_a_metric")
    message = str(excinfo.value)
    assert "HEALTH_PRIVATE_FIELDS" in message
    assert "'not_a_metric'" in _unknown_part(message)
    valid_part = message.split("Valid names:")[1]
    for key in METRIC_KEYS:
        assert key in valid_part


def test_typo_of_a_real_metric_is_rejected():
    with pytest.raises(ValueError) as excinfo:
        _parse_private_fields("weight")
    assert "'weight'" in _unknown_part(str(excinfo.value))


def test_mixed_valid_and_invalid_fields_are_rejected_not_partially_applied():
    with pytest.raises(ValueError) as excinfo:
        _parse_private_fields("weight,mood")
    unknown = _unknown_part(str(excinfo.value))
    assert "'weight'" in unknown
    assert "'mood'" not in unknown  # mood is valid; only the bad name is reported


def test_multiple_unknown_fields_are_all_reported():
    with pytest.raises(ValueError) as excinfo:
        _parse_private_fields("weight, steps, sleep ,Mood")
    unknown = _unknown_part(str(excinfo.value))
    for name in ("'Mood'", "'sleep'", "'weight'"):
        assert name in unknown
    assert "'steps'" not in unknown
    assert unknown.index("'Mood'") < unknown.index("'sleep'") < unknown.index("'weight'")  # sorted, stable


@pytest.mark.parametrize("raw", ["Mood", "MOOD,Weight_KG", "mood;weight_kg", "mood weight_kg"])
def test_case_and_separator_mistakes_are_rejected(raw):
    """The spellings the privacy audit (SEC-007) found silently parsed to an empty set."""
    with pytest.raises(ValueError, match="HEALTH_PRIVATE_FIELDS"):
        _parse_private_fields(raw)


# ---- startup is refused ---------------------------------------------------------------------------------------------


@pytest.fixture
def fresh_modules():
    for name in SERVER_MODULES:
        sys.modules.pop(name, None)
    yield
    for name in SERVER_MODULES:
        sys.modules.pop(name, None)


def test_privacy_module_import_fails_on_invalid_config(monkeypatch, fresh_modules):
    monkeypatch.setenv("HEALTH_PRIVATE_FIELDS", "weight")
    with pytest.raises(ValueError, match="'weight'"):
        import privacy  # noqa: F401


def test_server_import_fails_on_invalid_config(tmp_path, monkeypatch, fresh_modules):
    monkeypatch.setenv("HEALTH_DB_PATH", str(tmp_path / "health.db"))
    monkeypatch.setenv("HEALTH_PRIVATE_FIELDS", "weight,mood")
    with pytest.raises(ValueError, match="'weight'"):
        import server  # noqa: F401
    assert "server" not in sys.modules  # no half-configured server is left behind for a later import


def test_server_import_accepts_valid_config_with_whitespace(tmp_path, monkeypatch, fresh_modules):
    monkeypatch.setenv("HEALTH_DB_PATH", str(tmp_path / "health.db"))
    monkeypatch.setenv("HEALTH_PRIVATE_FIELDS", " weight_kg , mood ")
    import server

    assert server.PRIVATE_FIELDS == frozenset({"weight_kg", "mood"})


def test_server_process_exits_before_serving_on_invalid_config(tmp_path):
    env = {
        **os.environ,
        "HEALTH_DB_PATH": str(tmp_path / "health.db"),
        "HEALTH_PRIVATE_FIELDS": "weight,mood",
        "FASTMCP_CHECK_FOR_UPDATES": "off",
    }
    env.pop("PORT", None)  # stdio transport, so a server that did start would exit on the closed stdin
    result = subprocess.run(
        [sys.executable, "server.py"],
        cwd=REPO,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode != 0
    assert "ValueError" in result.stderr
    assert "HEALTH_PRIVATE_FIELDS contains unknown metric name(s): 'weight'" in result.stderr
