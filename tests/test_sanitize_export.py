"""
scripts/sanitize_export.py: a sanitized export must still import the same way, and must not keep what it
promises to remove. Run against the synthetic exports in sample_data/, never real data.
"""

import contextlib
import io
import json
import sqlite3
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from init_db import init_health_db  # noqa: E402

SCRIPT = REPO / "scripts" / "sanitize_export.py"


def _sanitize(src: Path, dst: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(src), "-o", str(dst), *extra], capture_output=True, text=True, check=True
    )


def _projection(src: Path, adapter: str, db: Path) -> tuple[dict, str]:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        init_health_db(src, db, False, adapter)
    conn = sqlite3.connect(db)
    counts = dict(conn.execute("SELECT metric, COUNT(*) FROM daily_metrics GROUP BY metric"))
    (first,) = conn.execute("SELECT MIN(date) FROM daily_metrics").fetchone()
    return counts, first


@pytest.mark.parametrize(
    ("sample", "adapter"),
    [("apple_health_sample.xml", "apple-health"), ("whoop_sample.json", "whoop"), ("health_sample.csv", "csv")],
)
def test_a_sanitized_export_imports_the_same_days_shifted_by_whole_weeks(tmp_path, sample, adapter):
    src = REPO / "sample_data" / sample
    dst = tmp_path / sample
    _sanitize(src, dst)
    original, original_first = _projection(src, adapter, tmp_path / "original.db")
    sanitized, sanitized_first = _projection(dst, adapter, tmp_path / "sanitized.db")
    assert sanitized == original
    shift = (date.fromisoformat(sanitized_first) - date.fromisoformat(original_first)).days
    assert shift < 0 and shift % 7 == 0  # into the past, weekdays kept


def test_apple_health_sources_devices_and_metadata_are_removed(tmp_path):
    src = tmp_path / "export.xml"
    src.write_text(
        '<?xml version="1.0"?><HealthData>'
        '<Record type="HKQuantityTypeIdentifierStepCount" sourceName="Jane Doe\'s iPhone" '
        'device="&lt;HKDevice: name:Jane&gt;" '
        'unit="count" value="100" startDate="2026-03-02 08:00:00 +0100" endDate="2026-03-02 08:05:00 +0100">'
        '<MetadataEntry key="HKTimeZone" value="Europe/Oslo"/></Record>'
        "</HealthData>",
        encoding="utf-8",
    )
    dst = tmp_path / "sample.xml"
    _sanitize(src, dst, "--shift-days", "-14")
    text = dst.read_text(encoding="utf-8")
    assert "Jane" not in text and "MetadataEntry" not in text and "device=" not in text
    (record,) = ET.parse(dst).getroot()
    assert record.get("sourceName") == "Source 1"
    assert record.get("startDate") == "2026-02-16 08:00:00 +0100"  # time and offset untouched


def test_json_ids_are_pseudonymized_consistently_and_personal_keys_dropped(tmp_path):
    src = tmp_path / "export.json"
    src.write_text(
        json.dumps(
            {
                "email": "jane@example.com",
                "records": [
                    {"sleep_id": "abc-123", "start": "2026-03-02T01:00:00Z"},
                    {"sleep_id": "abc-123", "start": "2026-03-03T01:00:00Z"},
                ],
            }
        ),
        encoding="utf-8",
    )
    dst = tmp_path / "sample.json"
    _sanitize(src, dst, "--shift-days", "-7")
    out = json.loads(dst.read_text(encoding="utf-8"))
    assert "email" not in out
    first, second = out["records"]
    assert first["sleep_id"] == second["sleep_id"] != "abc-123"  # still recognisably the same record
    assert first["start"] == "2026-02-23T01:00:00Z"
