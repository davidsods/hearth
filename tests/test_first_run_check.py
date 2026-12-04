"""CI smoke for hearth-first-run-check.sh (dry-run / --help; no real Mac)."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FIRST_RUN = REPO_ROOT / "scripts" / "hearth-first-run-check.sh"
TOKEN_PATTERN = re.compile(r"[0-9]{6,}:[A-Za-z0-9_-]{25,}")


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, **(env or {})}
    return subprocess.run(
        ["bash", str(FIRST_RUN), *args],
        text=True,
        cwd=REPO_ROOT,
        env=merged,
        capture_output=True,
        timeout=120,
        check=False,
    )


def test_first_run_check_help():
    proc = _run("--help")
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "hearth-first-run-check.sh" in proc.stdout
    assert "Telegram" in proc.stdout
    combined = proc.stdout + proc.stderr
    assert not TOKEN_PATTERN.search(combined)


def test_first_run_check_dry_run():
    proc = _run(env={"HEARTH_FIRST_RUN_DRY_RUN": "1"})
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "RESULT: PASS (dry-run)" in proc.stdout
    assert "remove-everything" in proc.stdout.lower() or "would run uninstall" in proc.stdout
    combined = proc.stdout + proc.stderr
    assert not TOKEN_PATTERN.search(combined)


def test_first_run_script_listed_in_mac_verify_tree():
    text = (REPO_ROOT / "scripts" / "hearth-mac-verify.sh").read_text(encoding="utf-8")
    assert "--checks-only" in text