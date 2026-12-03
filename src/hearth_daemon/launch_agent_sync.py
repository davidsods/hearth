"""Sync user LaunchAgent plist to the stable hearth-daemon-launch wrapper (matches Hearth.app DaemonManager)."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

LABEL = "com.hearth.daemon"
BUNDLE_ID = "com.hearth.app"

_WRAPPER_BODY = """#!/bin/bash
set -euo pipefail
SUP="$(cd "$(dirname "$0")/.." && pwd)"
exec "${SUP}/venv/bin/python" -m hearth_daemon
"""


def default_app_support() -> Path:
    return Path.home() / "Library/Application Support/Hearth"


def launch_agent_plist_path() -> Path:
    return Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def wrapper_path(app_support: Path | None = None) -> Path:
    base = app_support or default_app_support()
    return base / "bin" / "hearth-daemon-launch"


def venv_python_path(app_support: Path | None = None) -> Path:
    base = app_support or default_app_support()
    return base / "venv" / "bin" / "python"


def build_plist_dict(app_support: Path) -> dict:
    wrapper = wrapper_path(app_support)
    return {
        "Label": LABEL,
        "ProgramArguments": [str(wrapper)],
        "AssociatedBundleIdentifiers": [BUNDLE_ID],
        "WorkingDirectory": str(app_support),
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(app_support / "logs" / "hearth-daemon.stdout.log"),
        "StandardErrorPath": str(app_support / "logs" / "hearth-daemon.stderr.log"),
    }


def ensure_wrapper(app_support: Path) -> Path:
    dest = wrapper_path(app_support)
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = _WRAPPER_BODY.encode("utf-8")
    if dest.exists() and dest.read_bytes() == data and os.access(dest, os.X_OK):
        return dest
    dest.write_bytes(data)
    dest.chmod(0o755)
    return dest


def launchctl_job_registered(uid: int | None = None) -> bool:
    uid = uid if uid is not None else os.getuid()
    service = f"gui/{uid}/{LABEL}"
    try:
        subprocess.run(
            ["/bin/launchctl", "print", service],
            check=True,
            capture_output=True,
        )
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def sync_launch_agent(
    *,
    app_support: Path | None = None,
    load_if_needed: bool = True,
) -> tuple[str, bool]:
    """
    Write wrapper + plist when venv exists.

    Returns (status, changed) where status is ok | skipped_no_venv | error:...
    """
    base = app_support or default_app_support()
    py = venv_python_path(base)
    if not py.is_file():
        return "skipped_no_venv", False

    try:
        ensure_wrapper(base)
        base.joinpath("logs").mkdir(parents=True, exist_ok=True)
        plist = launch_agent_plist_path()
        plist.parent.mkdir(parents=True, exist_ok=True)
        new_data = plistlib.dumps(build_plist_dict(base), fmt=plistlib.FMT_XML)
        prior = plist.read_bytes() if plist.is_file() else None
        changed = prior != new_data
        if changed:
            plist.write_bytes(new_data)
        if load_if_needed and (changed or not launchctl_job_registered()):
            subprocess.run(
                ["/bin/launchctl", "load", "-w", str(plist)],
                check=True,
            )
        elif load_if_needed and not changed and launchctl_job_registered():
            pass
        return "ok", changed
    except OSError as exc:
        return f"error:{exc}", False
    except subprocess.CalledProcessError as exc:
        return f"error:launchctl:{exc.returncode}", False


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Sync hearth-daemon LaunchAgent plist to launch wrapper")
    parser.add_argument(
        "--app-support",
        type=Path,
        default=None,
        help="Application Support/Hearth directory (default: ~/Library/Application Support/Hearth)",
    )
    parser.add_argument(
        "--load",
        dest="load",
        action="store_true",
        help="launchctl load -w when plist changes or job missing",
    )
    parser.add_argument(
        "--no-load",
        dest="load",
        action="store_false",
        help="Only write wrapper/plist; do not load",
    )
    parser.set_defaults(load=True)
    args = parser.parse_args(argv)
    status, changed = sync_launch_agent(app_support=args.app_support, load_if_needed=args.load)
    if status == "skipped_no_venv":
        print("launch-agent-sync: skipped (venv not installed — complete Hearth.app onboarding first)")
        return 0
    if status.startswith("error:"):
        print(f"launch-agent-sync: FAIL ({status})", file=sys.stderr)
        return 1
    if changed:
        print("launch-agent-sync: updated LaunchAgent plist (hearth-daemon-launch)")
    else:
        print("launch-agent-sync: already using hearth-daemon-launch wrapper")
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(main())