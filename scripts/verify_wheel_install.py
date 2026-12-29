"""Install a built wheel into a clean venv and verify it works away from the checkout.

Usage: python scripts/verify_wheel_install.py <wheel> <sample-csv>

The venv lives in a temporary directory and every check runs from another temporary
directory with ``python -I``, so nothing can be imported from the repository checkout.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

REQUIRED_FILES = {
    "server.py", "init_db.py", "logic.py", "metric_registry.py", "analytics.py", "evidence.py",
    "import_adapters.py", "data_health.py", "doctor.py", "errors.py", "ingest.py", "privacy.py",
    "schemas.py", "source_coverage.py", "telemetry.py", "http_auth.py",
    "tools/__init__.py", "tools/health.py", "tools/measurements.py", "tools/status.py", "tools/workouts.py",
    "db/__init__.py", "db/schema.sql", "db/invariant.py", "db/aggregation.py", "db/backup.py",
    "qs_evidence/__init__.py", "qs_evidence/models.py", "qs_evidence/registry.py",
    "qs_evidence/registry.yaml", "qs_evidence/resolver.py", "qs_evidence/sample.py",
    "integrations/jev/__init__.py", "integrations/jev/adapter.py", "integrations/jev/schemas.py",
}  # fmt: skip

ISOLATED_CHECK = """
import importlib.resources as resources
import sysconfig
from pathlib import Path

import db.invariant
import doctor
import init_db
import integrations.jev.adapter
import logic
import qs_evidence.registry
import server
import telemetry
import tools.health

site = Path(sysconfig.get_paths()["purelib"]).resolve()
for module in (server, init_db, doctor, logic, telemetry, tools.health, db.invariant, qs_evidence.registry,
               integrations.jev.adapter):
    origin = Path(module.__file__).resolve()
    assert origin.is_relative_to(site), f"{module.__name__} imported from {origin}, not {site}"
assert (resources.files("db") / "schema.sql").is_file(), "db/schema.sql missing"
assert (resources.files("qs_evidence") / "registry.yaml").is_file(), "qs_evidence/registry.yaml missing"
print("imports and resources OK; all modules resolve into", site)
"""


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    result = subprocess.run(cmd, capture_output=True, text=True, **kwargs)
    if result.returncode != 0:
        sys.exit(f"FAILED: {' '.join(cmd)}\n{result.stdout}\n{result.stderr}")
    return result


def main() -> None:
    wheel, sample_csv = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()

    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        metadata = zf.read(next(n for n in names if n.endswith(".dist-info/METADATA"))).decode()
    assert not REQUIRED_FILES - names, f"wheel is missing: {sorted(REQUIRED_FILES - names)}"
    assert not [n for n in names if n.startswith("qs_evidence/tests")], "tests leaked into wheel"
    version = re.search(r"^Version: (.+)$", metadata, re.M).group(1)  # type: ignore[union-attr]
    print(f"wheel file list OK ({wheel.name})")

    with tempfile.TemporaryDirectory() as tmp:
        venv_dir, workdir = Path(tmp) / "venv", Path(tmp) / "run"
        workdir.mkdir()
        run([sys.executable, "-m", "venv", str(venv_dir)])
        bindir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
        python = str(bindir / "python")
        run([python, "-m", "pip", "install", "--disable-pip-version-check", "-q", str(wheel)])

        env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTHONHOME"}}
        env["HEALTH_DB_PATH"] = str(workdir / "health.db")
        kw = {"cwd": workdir, "env": env}

        print(run([python, "-I", "-c", ISOLATED_CHECK], **kw).stdout.strip())

        run([str(bindir / "quantified-self-mcp"), "--help"], **kw)
        shown = run([str(bindir / "quantified-self-mcp"), "--version"], **kw).stdout.strip()
        assert shown.endswith(f" {version}"), f"--version printed {shown!r}, wheel is {version}"
        print(f"CLI --help and --version OK ({shown})")

        run([str(bindir / "quantified-self-init-db"), str(sample_csv)], **kw)
        import sqlite3

        with sqlite3.connect(workdir / "health.db") as conn:
            rows = conn.execute("SELECT COUNT(*) FROM daily_metrics").fetchone()[0]
        assert rows > 0, "database initialization loaded no rows"
        print(f"database initialization OK ({rows} rows)")

        print(
            run(
                [python, "-I", str(HERE / "mcp_handshake.py"), str(bindir / "quantified-self-mcp")], **kw
            ).stdout.strip()
        )


if __name__ == "__main__":
    main()
