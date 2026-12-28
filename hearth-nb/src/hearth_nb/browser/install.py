"""Download the Chromium build that the pinned Playwright needs (HEA-608). Runs only when the user asks."""

from __future__ import annotations

import os
import subprocess
import sys

INSTALL_COMMAND = "python -m hearth_nb browser install"


def chromium_installed() -> bool:
    """Whether every part Playwright needs is there: Chromium and its separate headless build. Works offline."""
    try:
        plan = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "--dry-run", "chromium"],
            check=False, capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    folders = [line.split(":", 1)[1].strip() for line in plan.stdout.splitlines() if "Install location:" in line]
    return bool(folders) and all(os.path.exists(os.path.join(folder, "INSTALLATION_COMPLETE")) for folder in folders)


def run_browser_cli(args: list[str]) -> int:
    if args != ["install"]:
        print(f"usage: {INSTALL_COMMAND}", file=sys.stderr)
        return 2
    if sys.platform != "darwin":
        print("Hearth's browser requires macOS.", file=sys.stderr)
        return 1
    if chromium_installed():
        print("Hearth's browser is already installed.")
        return 0
    print("Downloading Hearth's browser (Chromium). It takes about 450 MB of disk space.", flush=True)
    try:
        done = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=False).returncode == 0
    except OSError:
        done = False
    if done and chromium_installed():
        print("Hearth's browser is installed.")
        return 0
    print("Hearth's browser could not be installed. Check your connection and try again.", file=sys.stderr)
    return 1
