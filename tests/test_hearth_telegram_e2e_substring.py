"""HEA-102: assistant substring check must not false-fail under pipefail."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "hearth-telegram-e2e.sh"


def test_telegram_e2e_substring_self_test() -> None:
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--self-test"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "self-test ok" in proc.stdout


def test_grep_q_pipefail_false_fails_a_long_match() -> None:
    """The old check: grep -q exits early, pipefail reports a miss (status 141)."""
    script = r"""
set -o pipefail
{
  printf '%s\n' "San Francisco"
  dd if=/dev/zero bs=600000 count=1 2>/dev/null | tr '\0' 'y'
} | grep -Fqi -- "San Francisco"
printf '%s\n' "$?"
"""
    proc = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    status = (proc.stdout or "").strip().splitlines()[-1]
    assert status != "0", proc.stdout + proc.stderr
    text = SCRIPT.read_text(encoding="utf-8")
    assert "grep -Fqi --" not in text
    assert "e2e_reply_contains" in text


def test_self_test_does_not_need_telegram(tmp_path: Path) -> None:
    env = {**os.environ, "HOME": str(tmp_path)}
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--self-test"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
