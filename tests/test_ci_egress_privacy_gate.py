"""HEA-123 CI egress privacy gate script."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE = REPO_ROOT / "scripts" / "ci_egress_privacy_gate.py"


@pytest.mark.timeout(210)  # runs the full egress gate script
def test_ci_egress_privacy_gate_passes_loopback_only() -> None:
    pytest.importorskip("nanobot")
    import tempfile

    cache = tempfile.mkdtemp(prefix="hearth-tiktoken-test-")
    import tiktoken

    os.environ["TIKTOKEN_CACHE_DIR"] = cache
    tiktoken.get_encoding("cl100k_base")
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src"), "TIKTOKEN_CACHE_DIR": cache}
    proc = subprocess.run(
        [sys.executable, str(GATE)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "EGRESS_FAIL" not in proc.stderr