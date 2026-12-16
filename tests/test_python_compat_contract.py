"""The declared Python support must match what CI tests, and --version must match the release."""

import json
import re
from pathlib import Path

import yaml

import server

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = (ROOT / "pyproject.toml").read_text(encoding="utf-8")


def _version_tuple(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def _ci_matrix() -> list[str]:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    return [str(v) for v in workflow["jobs"]["test-matrix"]["strategy"]["matrix"]["python-version"]]


def test_declared_python_support_matches_the_ci_matrix():
    tested = sorted(_ci_matrix(), key=_version_tuple)
    classifiers = sorted(re.findall(r'"Programming Language :: Python :: (3\.\d+)"', PYPROJECT), key=_version_tuple)
    assert classifiers == tested, "classifiers must list exactly the Python versions CI tests"

    floor = re.search(r'^requires-python = ">=(3\.\d+)"$', PYPROJECT, re.M)
    assert floor and floor.group(1) == tested[0], "requires-python floor must be the oldest tested version"
    mypy_target = re.search(r'^python_version = "(3\.\d+)"$', PYPROJECT, re.M)
    assert mypy_target and mypy_target.group(1) == tested[0], "mypy must target the oldest supported version"


def test_ci_matrix_runs_every_version_without_masking_failures():
    workflow_text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    matrix_job = yaml.safe_load(workflow_text)["jobs"]["test-matrix"]
    assert matrix_job["strategy"]["fail-fast"] is False
    assert "exclude" not in matrix_job["strategy"]["matrix"]
    assert "continue-on-error" not in workflow_text


def test_reported_version_matches_the_released_version():
    declared = re.search(r'^version = "([^"]+)"$', PYPROJECT, re.M)
    assert declared and server.__version__ == declared.group(1)
    manifest = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    assert manifest["version"] == declared.group(1)
