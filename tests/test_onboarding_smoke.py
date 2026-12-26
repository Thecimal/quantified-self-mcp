"""First-run journey from a built wheel, as docs/getting-started.md describes it.

Fresh venv (the `installed` fixture of test_clean_install_smoke.py) and an isolated home directory:
demo -> doctor -> client configuration -> server started from that configuration -> MCP handshake ->
the tool calls behind the five example questions. A desktop client cannot run in CI, so the
configuration it would read is validated and then executed directly.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
import threading
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from test_clean_install_smoke import _clean_env, _run, installed  # type: ignore[import-not-found]  # noqa: F401

REPO = Path(__file__).resolve().parent.parent
GUIDE = REPO / "docs" / "getting-started.md"
README = REPO / "README.md"
QUESTIONS = [
    "How has my sleep duration changed over the last 30 days?",
    "What happened to my resting heart rate during the last month?",
    "Which health metrics have the strongest and weakest data coverage over the last 60 days?",
    "What patterns exist between my sleep duration and workout minutes?",
    "Which changes in the last 14 days are statistically supported, and which are only suggestive?",
]
QUESTION_TOOLS = [
    "calculate_metric_trend",
    "calculate_metric_trend",
    "get_baseline",
    "find_metric_correlation",
    "get_recent_changes",
]
# Days with a value among the demo's 60 (seed 42): the table in docs/getting-started.md.
COVERAGE = {
    "steps": 60,
    "sleep_hours": 60,
    "resting_heart_rate": 60,
    "workout_minutes": 58,
    "mood": 57,
    "weight_kg": 55,
    "water_ml": 52,
    "heart_rate": 0,
    "hrv_ms": 0,
}


def _values(db_path: Path) -> list:
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return conn.execute("SELECT date, metric, value FROM daily_metrics ORDER BY 1, 2").fetchall()


def test_documented_questions_are_the_tested_ones():
    guide, readme = GUIDE.read_text(encoding="utf-8"), README.read_text(encoding="utf-8")
    for question in QUESTIONS:
        assert question in guide and question in readme
    documented = re.findall(r"^\*\*Tool:\*\* `(\w+)`", guide, flags=re.MULTILINE)
    assert documented == QUESTION_TOOLS


async def test_first_run_journey(installed, tmp_path):  # noqa: F811
    bindir, exe, venv_dir = installed["bindir"], installed["exe"], installed["work"] / "venv"
    home = tmp_path / "home"
    home.mkdir()
    env = _clean_env(tmp_path / "unused")
    del env["HEALTH_DB_PATH"]
    env.pop("HEALTH_PRIVATE_FIELDS", None)
    env.pop("HEALTH_DB_PASSPHRASE", None)
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home / "appdata"), XDG_DATA_HOME=str(home / "data"))

    def command(name: str, *args: str) -> list[str]:
        path = bindir / f"quantified-self-{name}{exe}"
        assert path.is_file(), f"entry point {path.name} was not installed"
        return [str(path), *args]

    db_path = home / "quantified-self-demo.db"
    at = ("--db-path", str(db_path))

    first = _run(command("doctor", *at), env=env, cwd=tmp_path)
    assert "expected on a first run" in first.stdout and "FAIL" not in first.stdout
    assert not db_path.exists()

    _run(command("init-db", "--demo", *at), env=env, cwd=tmp_path)
    seeded = _values(db_path)
    _run(command("init-db", "--demo", *at), env=env, cwd=tmp_path)
    assert _values(db_path) == seeded, "repeating onboarding changed the database"

    report = _run(command("doctor", *at), env=env, cwd=tmp_path).stdout
    assert "FAIL" not in report and "WARN" not in report, report
    assert "Database contains 60 days" in report and "SYNTHETIC" in report

    # A personal database at the default location is created outside the venv and survives --demo.
    csv_path = tmp_path / "mine.csv"
    shutil.copy(REPO / "sample_data" / "health_sample.csv", csv_path)
    _run(command("init-db", str(csv_path)), env=env, cwd=tmp_path)
    (personal,) = [p for p in home.rglob("health.db")]
    assert not personal.is_relative_to(venv_dir)
    mine = _values(personal)
    refused = subprocess.run(command("init-db", "--demo"), env=env, cwd=tmp_path, capture_output=True, text=True)
    assert refused.returncode != 0 and "did not touch it" in refused.stderr
    assert _values(personal) == mine

    config = json.loads(_run(command("doctor", "--print-config", *at), env=env, cwd=tmp_path).stdout)
    server = config["mcpServers"]["quantified-self"]
    assert Path(server["command"]).is_absolute() and Path(server["command"]).is_file()
    assert Path(server["env"]["HEALTH_DB_PATH"]) == db_path.resolve()

    # The raw handshake a desktop client performs.
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "ci", "version": "0"}},
    }
    with subprocess.Popen(
        [server["command"]],
        env={**env, **server["env"]},
        cwd=tmp_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as process:
        watchdog = threading.Timer(60, process.kill)
        watchdog.start()
        try:
            assert process.stdin and process.stdout
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
            response = json.loads(process.stdout.readline())
        finally:
            watchdog.cancel()
            process.kill()
    assert response["id"] == 1 and response["result"]["serverInfo"]["name"]

    transport = StdioTransport(command=server["command"], args=[], env={**env, **server["env"]}, cwd=str(tmp_path))
    today = date.today()
    async with Client(transport) as client:
        assert set(QUESTION_TOOLS) <= {tool.name for tool in await client.list_tools()}

        async def call(tool: str, **arguments):
            return (await client.call_tool(tool, arguments)).structured_content

        for metric in ("sleep_hours", "resting_heart_rate"):
            result = await call(QUESTION_TOOLS[0], metric=metric)
            assert result["trend"]["n"] == 30
            assert result["claim"]["decision"]["tier"] == "suggestive"

        window = {"start_date": str(today - timedelta(days=60)), "end_date": str(today - timedelta(days=1))}
        for metric, days in COVERAGE.items():
            result = await call("get_baseline", metric=metric, **window)
            assert result["baseline"]["n"] == days, metric

        result = await call("find_metric_correlation", metric_a="sleep_hours", metric_b="workout_minutes")
        assert result["n"] == 58 and abs(result["r"]) < 0.3
        assert result["claim"]["decision"]["tier"] == "suggestive"

        changes = (await call("get_recent_changes", days=14))["changes"]
        assert changes
        assert {change["claim"]["decision"]["tier"] for change in changes} <= {"insufficient", "suggestive"}
