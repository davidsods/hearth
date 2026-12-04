"""mac-verify-preflight.sh dry-run on Linux CI (no Mac UI)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PREFLIGHT = REPO_ROOT / "scripts" / "mac-verify-preflight.sh"


def test_mac_verify_preflight_dry_run_linux_passes() -> None:
    env = {
        **os.environ,
        "HEARTH_MAC_VERIFY_PREFLIGHT_DRY_RUN": "1",
        "PYTHONPATH": str(REPO_ROOT / "src"),
    }
    proc = subprocess.run(
        ["bash", str(PREFLIGHT)],
        text=True,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "PREFLIGHT summary: PASS (dry-run)" in proc.stdout
    text = PREFLIGHT.read_text(encoding="utf-8")
    assert "open -a Telegram" in text
    assert "raise" in text