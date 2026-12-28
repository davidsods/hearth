"""Forge gate: native work refusal, browser safety paths, advisory-only merges."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts" / "forge"
GATE = ROOT / "scripts" / "forge-hearth.py"


def _gate():
    spec = importlib.util.spec_from_file_location("forge_hearth", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_native_forge_work_is_refused_and_names_dispatch():
    env = os.environ.copy()
    env.pop("HEARTH_FORGE_DISPATCH", None)
    result = subprocess.run(
        [sys.executable, str(WRAPPER), "work", "hea-605", "--tool", "codex"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 2
    assert "scripts/forge-hearth.py dispatch" in result.stderr
    assert "Refusing native" in result.stderr


def test_browser_routing_files_classify_as_safety():
    gate = _gate()
    for name in (
        "hearth-nb/src/hearth_nb/browser/plain_open.py",
        "hearth-nb/src/hearth_nb/browser/form_post.py",
        "hearth-nb/src/hearth_nb/browser/runtime.py",
    ):
        assert gate.route([name], "normal") == "architecture", name


def test_forge_gate_does_not_approve_or_perform_a_merge():
    gate = _gate()
    try:
        gate.merge(None, [], "0" * 40)
    except gate.Hold as error:
        assert "advisory only" in str(error)
        assert "Pip review" in str(error)
    else:
        raise AssertionError("merge gate approved or performed a merge")
