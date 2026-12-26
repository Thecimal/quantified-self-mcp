"""quantified-self-doctor: first-run and environment diagnostic.

Every line is PASS, WARN or FAIL, and each FAIL (and most WARNs) says what to do next. It only reads:
nothing is created, migrated or repaired, and no health values, credentials or environment variable values
other than the database location are printed. Exit status is 1 if anything FAILs.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shlex
import shutil
import sqlite3
import sys
import sysconfig
from pathlib import Path

from logic import SCHEMA_VERSION, default_data_dir, is_demo_only, readonly_connection

# Same resolution as server.py and init_db.py: HEALTH_DB_PATH if set, otherwise the default data
# directory. A bare relative Path("data") only matched a source checkout run from its root.
HEALTH_DB = Path(
    os.environ.get("HEALTH_DB_PATH", default_data_dir(Path(__file__).resolve().parent) / "health.db")
).expanduser()

SERVER_COMMAND = "quantified-self-mcp"


class Report:
    def __init__(self) -> None:
        self.failed = False
        self.next_step: str | None = None

    def passed(self, message: str) -> None:
        print(f"PASS  {message}")

    def warn(self, message: str, next_step: str | None = None) -> None:
        self._problem("WARN", message, next_step)

    def fail(self, message: str, next_step: str) -> None:
        self.failed = True
        self._problem("FAIL", message, next_step)

    def _problem(self, label: str, message: str, next_step: str | None) -> None:
        print(f"{label}  {message}")
        if next_step:
            print(f"      -> {next_step}")
            # The first problem that has a remedy is what to do first.
            self.next_step = self.next_step or next_step


def _quote(path: Path) -> str:
    return f'"{path}"' if os.name == "nt" else shlex.quote(str(path))


def find_server_command() -> str | None:
    """Absolute path of the server executable: from this installation first, then PATH."""
    found = shutil.which(SERVER_COMMAND, path=sysconfig.get_path("scripts")) or shutil.which(SERVER_COMMAND)
    return os.path.abspath(found) if found else None


def client_config(command: str, db_path: Path) -> dict:
    """A Claude Desktop / Cursor entry. Absolute paths, because GUI apps do not inherit the shell's PATH."""
    return {"mcpServers": {"quantified-self": {"command": command, "env": {"HEALTH_DB_PATH": str(db_path.resolve())}}}}


def check_python(report: Report) -> None:
    # Reachable despite requires-python: `python3 doctor.py` from an interpreter pip never touched.
    version = f"Python {sys.version_info.major}.{sys.version_info.minor}"
    if sys.version_info >= (3, 10):  # noqa: UP036
        report.passed(f"{version} is supported")
    else:
        report.fail(f"{version} is too old", "Install Python 3.10 or newer")


def check_dependencies(report: Report) -> None:
    modules = {"fastmcp": "fastmcp", "pydantic": "pydantic", "yaml": "pyyaml", "server": "quantified-self-mcp"}
    missing = [package for module, package in modules.items() if importlib.util.find_spec(module) is None]
    if missing:
        report.fail(f"Missing packages: {', '.join(missing)}", "pip install --upgrade quantified-self-mcp")
    else:
        report.passed("Package and dependencies are available")


def check_environment(report: Report) -> None:
    """Settings that stop the server at start-up. Values are never echoed."""
    if importlib.util.find_spec("privacy") is not None:
        try:
            import privacy  # noqa: F401  (validates HEALTH_PRIVATE_FIELDS on import)
        except ValueError:
            report.fail(
                "HEALTH_PRIVATE_FIELDS contains an unknown metric name, so the server will not start",
                "Fix or unset HEALTH_PRIVATE_FIELDS (names are case-sensitive and comma-separated)",
            )
    if os.environ.get("HEALTH_DB_PASSPHRASE") and importlib.util.find_spec("sqlcipher3") is None:
        report.fail(
            "HEALTH_DB_PASSPHRASE is set but SQLCipher is not installed",
            "pip install 'quantified-self-mcp[encryption]', or unset the variable for an unencrypted database",
        )
    source = "from HEALTH_DB_PATH" if os.environ.get("HEALTH_DB_PATH") else "default location"
    report.passed(f"No required environment variables are missing (database path: {source} unless --db-path)")


def check_database(report: Report, db_path: Path) -> bool:
    """Whether there is a database file to inspect. Its absence is the normal first-run state."""
    if db_path.is_file():
        report.passed(f"Database found: {db_path}")
        if "site-packages" in db_path.parts:
            report.warn(
                "The database is inside the Python environment and can be lost when it is rebuilt",
                "Back it up with quantified-self-backup, then restore it to a path in your home folder",
            )
        return True
    if db_path.exists():
        report.fail(f"Database path is not a file: {db_path}", "Point --db-path or HEALTH_DB_PATH at a file")
        return False
    report.warn(
        f"No database yet at {db_path} (expected on a first run)",
        f"quantified-self-init-db --demo --db-path {_quote(db_path)}",
    )
    return False


def check_schema(report: Report, conn: sqlite3.Connection) -> bool:
    """Integrity and migration readiness. Returns whether the data tables can be read."""
    if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        report.fail("Database failed SQLite's integrity check", "Restore a backup: quantified-self-backup restore")
        return False
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        report.fail(
            f"Schema version {version} is newer than this release supports ({SCHEMA_VERSION})",
            "pip install --upgrade quantified-self-mcp",
        )
        return False
    if version < SCHEMA_VERSION:
        report.warn(
            f"Schema version {version}; the server migrates it to {SCHEMA_VERSION} on its next start",
            "Back it up first with quantified-self-backup create <file>, then start the server",
        )
        return False
    from db.invariant import verify

    if verify(conn)["status"] != "ok":
        report.fail(
            "Daily summaries do not match the raw measurements",
            "Restore a backup, or import your exports into a new database",
        )
    else:
        report.passed(f"Schema version {version}, integrity checks passed, no migration needed")
    return True


def check_days(report: Report, conn: sqlite3.Connection, db_path: Path) -> int:
    (count,) = conn.execute("SELECT COUNT(DISTINCT date) FROM daily_metrics").fetchone()
    if count == 0:
        report.warn(
            "Database contains 0 days",
            f"quantified-self-init-db --demo --db-path {_quote(db_path)}   (or import your own export)",
        )
    else:
        report.passed(f"Database contains {count} days")
    return count


def check_metrics(report: Report, conn: sqlite3.Connection) -> int:
    private = {name.strip() for name in os.environ.get("HEALTH_PRIVATE_FIELDS", "").split(",")}
    populated = {row[0] for row in conn.execute("SELECT DISTINCT metric FROM daily_metrics")} - private
    if populated:
        report.passed(f"{len(populated)} metrics have data ({', '.join(sorted(populated))})")
    else:
        report.warn("No metrics have data yet")
    return len(populated)


def check_demo(report: Report, conn: sqlite3.Connection) -> None:
    if is_demo_only(conn):
        report.passed("Demo data loaded: SYNTHETIC, not real health data")
    elif importlib.util.find_spec("sample_data.generate_sample_data") is None:
        report.warn("Demo generator is not installed", "Reinstall quantified-self-mcp")
    else:
        report.passed("Not a demo-only database (--demo will not write into one that holds data)")


def check_client_prerequisites(report: Report) -> None:
    command = find_server_command()
    if command:
        report.passed(f"MCP server command: {command}")
    else:
        report.fail(f"{SERVER_COMMAND} executable not found", "uv tool install quantified-self-mcp")


def inspect_database(report: Report, db_path: Path) -> None:
    try:
        with readonly_connection(db_path) as conn:
            if check_schema(report, conn):
                if check_days(report, conn, db_path):
                    check_metrics(report, conn)
                    check_demo(report, conn)
    except Exception as exc:  # the class name only: a driver message can quote file contents
        report.fail(
            f"Database could not be read ({type(exc).__name__})",
            "Check the file's permissions and HEALTH_DB_PASSPHRASE, or restore a backup",
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="quantified-self-doctor", description=__doc__.splitlines()[0])
    parser.add_argument("--db-path", type=Path, help="Database to check (default: HEALTH_DB_PATH or the default)")
    parser.add_argument(
        "--print-config",
        action="store_true",
        help="Print only the MCP client configuration (JSON) for this installation and database",
    )
    args = parser.parse_args(argv)
    db_path = (args.db_path or HEALTH_DB).expanduser()

    if args.print_config:
        command = find_server_command()
        if not command:
            print(f"{SERVER_COMMAND} executable not found: reinstall quantified-self-mcp", file=sys.stderr)
            return 1
        print(json.dumps(client_config(command, db_path), indent=2))
        return 0

    report = Report()
    print("Running quantified-self-doctor...\n")
    check_python(report)
    check_dependencies(report)
    check_environment(report)
    if check_database(report, db_path):
        inspect_database(report, db_path)
    check_client_prerequisites(report)

    print("\nNext step:")
    print(
        report.next_step
        or f"quantified-self-doctor --print-config --db-path {_quote(db_path)}   (then paste it into your client)"
    )
    return 1 if report.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
