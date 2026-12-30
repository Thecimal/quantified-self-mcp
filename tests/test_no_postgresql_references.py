"""Regression guard: this project is SQLite-only.

Fails if a PostgreSQL driver, connection string, or dependency is ever
reintroduced into project-owned files (source, config, docs, CI). Virtual
environments, caches, and other third-party/generated paths are excluded.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Patterns that would indicate PostgreSQL support creeping back in.
_POSTGRES_PATTERNS = re.compile(
    r"postgres(?:ql)?|psycopg2?|asyncpg|pg8000",
    re.IGNORECASE,
)
_CONNECTION_STRING_PATTERN = re.compile(r"postgres(?:ql)?://", re.IGNORECASE)


def _tracked_files() -> list[Path]:
    """Every file git tracks for this repo (excludes .git, venvs, etc. by construction)."""
    output = subprocess.run(
        ["git", "ls-files"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [REPO_ROOT / line for line in output.splitlines() if line]


def _is_probably_text(path: Path) -> bool:
    try:
        path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return False
    return True


def test_no_postgresql_references_in_tracked_files() -> None:
    offenders: list[str] = []
    for path in _tracked_files():
        # This test file itself legitimately names the patterns it guards against.
        if path == Path(__file__).resolve():
            continue
        if not _is_probably_text(path):
            continue
        text = path.read_text(encoding="utf-8")
        if _POSTGRES_PATTERNS.search(text):
            offenders.append(str(path.relative_to(REPO_ROOT)))

    assert not offenders, (
        "Found PostgreSQL reference(s) in project-owned file(s), but this project "
        f"is SQLite-only: {offenders}"
    )


def test_no_postgresql_dependencies_declared() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert not _POSTGRES_PATTERNS.search(pyproject), (
        "pyproject.toml must not declare a PostgreSQL dependency"
    )
    uv_lock = REPO_ROOT / "uv.lock"
    if uv_lock.is_file():
        assert not _POSTGRES_PATTERNS.search(uv_lock.read_text(encoding="utf-8")), (
            "uv.lock must not resolve a PostgreSQL dependency"
        )
    for requirements_file in sorted(REPO_ROOT.glob("requirements*.txt")):
        contents = requirements_file.read_text(encoding="utf-8")
        assert not _POSTGRES_PATTERNS.search(contents), (
            f"{requirements_file.name} must not declare a PostgreSQL dependency"
        )


def test_no_postgresql_connection_strings() -> None:
    for path in _tracked_files():
        if not _is_probably_text(path):
            continue
        if path == Path(__file__).resolve():
            continue
        text = path.read_text(encoding="utf-8")
        assert not _CONNECTION_STRING_PATTERN.search(text), (
            f"{path.relative_to(REPO_ROOT)} contains a postgres:// connection string"
        )
