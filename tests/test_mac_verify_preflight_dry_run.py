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


def test_mac_verify_preflight_dry_run_passes_when_uname_says_darwin(tmp_path: Path) -> None:
    """A Mac reports Darwin. Dry-run must still skip pmset and Telegram."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uname = bin_dir / "uname"
    uname.write_text("#!/bin/sh\necho Darwin\n", encoding="utf-8")
    uname.chmod(0o755)
    pmset = bin_dir / "pmset"
    pmset.write_text("#!/bin/sh\necho 'pmset should not run' >&2\nexit 1\n", encoding="utf-8")
    pmset.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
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
    assert "pmset should not run" not in (proc.stderr or "")
