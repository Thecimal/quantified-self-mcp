"""
Native schedulers for `quantified-self-sync sync`: a launchd agent on macOS, a systemd --user service and timer
on Linux. No Docker and no root.

The generated job runs the sync command with HEALTH_DB_PATH copied from the installing environment when it is
set. No credential is ever written into a unit or plist: the job reads tokens from the OS keychain at run time
(an environment-variable token, or HEALTH_DB_PASSPHRASE, is not available to it).
"""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

LAUNCHD_LABEL = "com.quantifiedself.sync"
SYSTEMD_UNIT = "quantified-self-sync"
MIN_INTERVAL_S = 15 * 60
MAX_INTERVAL_S = 7 * 24 * 3600
_INTERVAL = re.compile(r"^\s*(\d+)\s*([mhd])\s*$")
_UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400}
PASSED_ENV = ("HEALTH_DB_PATH",)


class ScheduleError(RuntimeError):
    pass


def parse_interval(text: str) -> int:
    """'30m', '6h' or '1d' -> seconds, between 15 minutes and 7 days."""
    match = _INTERVAL.match(text or "")
    if not match:
        raise ScheduleError(f"invalid interval {text!r}: use a number followed by m, h or d (e.g. 6h)")
    seconds = int(match.group(1)) * _UNIT_SECONDS[match.group(2)]
    if not MIN_INTERVAL_S <= seconds <= MAX_INTERVAL_S:
        raise ScheduleError("the interval must be between 15m and 7d")
    return seconds


def default_platform() -> str:
    if sys.platform == "darwin":
        return "launchd"
    if sys.platform.startswith("linux"):
        return "systemd"
    raise ScheduleError(f"scheduling is supported on macOS (launchd) and Linux (systemd), not {sys.platform}")


def sync_command() -> list[str]:
    """The absolute command the job runs: the installed console script next to this interpreter or on PATH, else
    this interpreter running sync_cli.py by path (works from a source checkout too)."""
    sibling = Path(sys.executable).parent / "quantified-self-sync"
    found = str(sibling) if sibling.is_file() else shutil.which("quantified-self-sync")
    if found:
        return [str(Path(found).resolve()), "sync"]
    return [sys.executable, str(Path(__file__).resolve().parent.parent / "sync_cli.py"), "sync"]


def job_environment(environ: dict[str, str] | None = None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    return {name: source[name] for name in PASSED_ENV if source.get(name)}


def launchd_plist(command: Sequence[str], interval_s: int, env: dict[str, str], log_path: Path) -> bytes:
    plist: dict[str, object] = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": list(command),
        "StartInterval": interval_s,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
    }
    if env:
        plist["EnvironmentVariables"] = dict(env)
    return plistlib.dumps(plist)


def _systemd_quote(arg: str) -> str:
    """Quote one argument for a systemd unit line: "%" and "$" would otherwise be expanded by systemd."""
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{escaped}"'


def systemd_units(command: Sequence[str], interval_s: int, env: dict[str, str]) -> tuple[str, str]:
    """(service, timer) unit file contents."""
    for value in (*command, *env.values()):
        if "\n" in value or "\r" in value:
            raise ScheduleError("a path or variable contains a newline; refusing to write a unit file")
    env_lines = "".join(f"Environment={_systemd_quote(f'{k}={v}')}\n" for k, v in env.items())
    service = (
        "[Unit]\n"
        "Description=Quantified Self MCP: sync wearable data into the local health database\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"{env_lines}"
        f"ExecStart={' '.join(_systemd_quote(a) for a in command)}\n"
    )
    timer = (
        "[Unit]\n"
        f"Description=Run {SYSTEMD_UNIT} every {interval_s // 60} minutes\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=5min\n"
        f"OnUnitActiveSec={interval_s}s\n"
        f"Unit={SYSTEMD_UNIT}.service\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return service, timer


@dataclass(frozen=True)
class SchedulePlan:
    files: dict[Path, bytes]  # path -> content to write
    activate: list[list[str]]  # commands run after writing
    deactivate: list[list[str]]  # commands run before removing


def plan(
    platform: str, interval_s: int, *, home: Path | None = None, environ: dict[str, str] | None = None
) -> SchedulePlan:
    home = home or Path.home()
    command = sync_command()
    env = job_environment(environ)
    if platform == "launchd":
        path = home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        log = home / "Library" / "Logs" / "quantified-self-sync.log"
        domain = f"gui/{os.getuid()}" if hasattr(os, "getuid") else "gui/0"
        return SchedulePlan(
            {path: launchd_plist(command, interval_s, env, log)},
            [["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"], ["launchctl", "bootstrap", domain, str(path)]],
            [["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"]],
        )
    if platform == "systemd":
        config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        unit_dir = config / "systemd" / "user"
        service, timer = systemd_units(command, interval_s, env)
        return SchedulePlan(
            {
                unit_dir / f"{SYSTEMD_UNIT}.service": service.encode("utf-8"),
                unit_dir / f"{SYSTEMD_UNIT}.timer": timer.encode("utf-8"),
            },
            [
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "--now", f"{SYSTEMD_UNIT}.timer"],
            ],
            [["systemctl", "--user", "disable", "--now", f"{SYSTEMD_UNIT}.timer"]],
        )
    raise ScheduleError(f"unknown scheduler {platform!r}; use launchd or systemd")


Runner = Callable[[list[str]], int]


def _run(command: list[str]) -> int:
    return subprocess.run(command, check=False).returncode


def install(schedule: SchedulePlan, *, activate: bool = True, runner: Runner = _run) -> list[Path]:
    """Write the files (0644, owner-writable only; launchd refuses group/world-writable plists) and, unless
    activate is False, load them. The first launchd command (bootout of an older copy) may fail harmlessly."""
    for path, content in schedule.files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(0o644)
    if activate:
        for index, command in enumerate(schedule.activate):
            code = runner(command)
            harmless = command[:2] == ["launchctl", "bootout"] and index == 0
            if code != 0 and not harmless:
                raise ScheduleError(f"{' '.join(command)} failed with exit code {code}")
    return list(schedule.files)


def uninstall(schedule: SchedulePlan, *, runner: Runner = _run) -> list[Path]:
    """Unload (best effort) and delete the files; returns the files that existed."""
    for command in schedule.deactivate:
        runner(command)
    removed = []
    for path in schedule.files:
        if path.exists():
            path.unlink()
            removed.append(path)
    if any(p.suffix == ".timer" for p in schedule.files):
        runner(["systemctl", "--user", "daemon-reload"])
    return removed
