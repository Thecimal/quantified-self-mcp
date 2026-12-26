"""Regression guard: docs/compatibility.md and docs/fixtures.md must not drift into unsupported claims.

This does not re-derive the whole matrix from the adapter code (that would just be a second, equally fallible
copy of the table) -- it enforces the narrower, checkable rules the docs themselves promise:

- No ambiguous `TBD` entries.
- Every real-export claim (the 🔬 symbol) names a provider this repo actually has real-data test evidence for.
- Every fixture file docs/fixtures.md's per-provider table points at either exists under sample_data/, or is
  explicitly marked as an inline (no-committed-file) fixture, and the test file that fixture is said to live in
  actually exists.

If you add real-export evidence for a new provider, add it to REAL_EXPORT_EVIDENCE below in the same change.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPATIBILITY_DOC = REPO_ROOT / "docs" / "compatibility.md"
FIXTURES_DOC = REPO_ROOT / "docs" / "fixtures.md"

# Provider -> a test file that independently recomputes expected values from a real (not synthetic) export and
# checks the importer against them. This is deliberately narrow: "a real-data test file exists" is a necessary
# condition for a 🔬 claim, not a replacement for reading what it actually covers (see compatibility.md#evidence
# for the per-metric detail -- not every metric for a 🔬 provider is itself real-export tested).
REAL_EXPORT_EVIDENCE: dict[str, Path] = {
    "Fitbit": REPO_ROOT / "tests" / "test_real_data_pmdata.py",
}


def _compatibility_text() -> str:
    return COMPATIBILITY_DOC.read_text(encoding="utf-8")


def _fixtures_text() -> str:
    return FIXTURES_DOC.read_text(encoding="utf-8")


def test_compatibility_doc_has_no_remaining_tbd() -> None:
    """A bare `TBD` table cell is the ambiguous status this doc exists to get rid of. This only checks table
    rows (lines starting with `|`), not prose -- prose is allowed to mention the word (e.g. this file's own
    "Keeping this table honest" section, which explains what the check below enforces)."""
    offending_rows = [
        line
        for line in _compatibility_text().splitlines()
        if line.startswith("|")
        and not line.lstrip("|").startswith("-")
        and any(cell.strip() == "TBD" for cell in line.strip("|").split("|"))
    ]
    assert not offending_rows, (
        "docs/compatibility.md still has a table row with an ambiguous TBD cell; replace it with a precise "
        f"validation status (see the legend): {offending_rows}"
    )


def test_every_real_export_claim_names_a_provider_with_real_data_evidence() -> None:
    """Scoped to the main metric/provider matrix only -- the legend table above it also uses 🔬, in its
    "Symbol" column, which is a two-column table and would otherwise misalign against the matrix's header."""
    text = _compatibility_text()
    lines = text.splitlines()
    header_index = next(i for i, line in enumerate(lines) if line.startswith("| Metric"))
    header_line = lines[header_index]
    columns = [c.strip() for c in header_line.strip("|").split("|")][1:]

    matrix_lines: list[str] = []
    for line in lines[header_index + 1 :]:
        if not line.startswith("|"):
            break
        matrix_lines.append(line)

    rows = [line for line in matrix_lines if "🔬" in line and not line.lstrip("|").startswith("-")]
    assert rows, "expected at least one 🔬 (real-export tested) row in docs/compatibility.md's matrix"

    offending: list[str] = []
    for row in rows:
        cells = [c.strip() for c in row.strip("|").split("|")]
        metric = cells[0]
        for column, cell in zip(columns, cells[1:], strict=True):
            if "🔬" not in cell:
                continue
            if column not in REAL_EXPORT_EVIDENCE:
                offending.append(f"{metric} / {column}")
            elif not REAL_EXPORT_EVIDENCE[column].is_file():
                offending.append(f"{metric} / {column} (evidence file missing)")

    assert not offending, (
        "docs/compatibility.md marks a provider as real-export tested (🔬) with no real-data test evidence on "
        f"disk, or that provider is not registered in REAL_EXPORT_EVIDENCE: {offending}"
    )


def test_fixture_file_claims_in_fixtures_doc_exist() -> None:
    text = _fixtures_text()
    table_start = text.index("## Per-provider fixtures")
    table_end = text.index("## Adding or regenerating a fixture", table_start)
    table = text[table_start:table_end]

    missing_committed: list[str] = []
    missing_inline_test: list[str] = []

    for line in table.splitlines():
        if not line.startswith("|") or line.lstrip("|").startswith("-") or line.startswith("| Provider"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 2:
            continue
        provider, fixture_cell = cells[0], cells[1]

        inline_match = re.search(r"inline in `([^`]+)`", fixture_cell)
        if inline_match:
            test_file = REPO_ROOT / inline_match.group(1)
            if not test_file.is_file():
                missing_inline_test.append(f"{provider}: {inline_match.group(1)}")
            continue

        file_match = re.search(r"`(sample_data/[^`]+)`", fixture_cell)
        if file_match:
            fixture_path = REPO_ROOT / file_match.group(1)
            if not fixture_path.is_file():
                missing_committed.append(f"{provider}: {file_match.group(1)}")

    assert not missing_committed, (
        f"docs/fixtures.md names a sample_data/ fixture file that does not exist: {missing_committed}"
    )
    assert not missing_inline_test, (
        f"docs/fixtures.md names an inline fixture's test file that does not exist: {missing_inline_test}"
    )
