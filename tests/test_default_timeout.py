"""The suite has a default per-test timeout so hangs fail fast (HEA-204)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def test_default_timeout_is_configured(pytestconfig: pytest.Config) -> None:
    assert pytestconfig.pluginmanager.hasplugin("timeout")
    assert 0 < float(pytestconfig.getini("timeout")) <= 60


def test_hung_test_fails_fast(tmp_path: Path) -> None:
    hung = tmp_path / "test_hung.py"
    hung.write_text("import time\n\ndef test_hang():\n    time.sleep(40)\n", encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", str(hung), "-q",
            "-c", str(REPO / "pyproject.toml"), "-o", "timeout=1", "-p", "no:cacheprovider",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "Timeout" in proc.stdout
