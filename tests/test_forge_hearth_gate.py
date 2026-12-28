"""Forge gate: native work refusal, browser safety paths, advisory-only merges."""

from __future__ import annotations

import importlib.util
import os
import pytest
import shutil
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


def _path_with_forge(tmp_path, source):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    target = bindir / "forge"
    shutil.copy(source, target)
    target.chmod(0o755)
    env = os.environ.copy()
    env.pop("HEARTH_FORGE_DISPATCH", None)
    env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
    found = shutil.which("forge", path=env["PATH"])
    assert found is not None
    assert Path(found).resolve() == target.resolve()
    return env


def test_native_forge_work_is_refused_and_names_dispatch(tmp_path):
    # PATH lookup, not a direct call to scripts/forge. The temp PATH holds the repo hook.
    env = _path_with_forge(tmp_path, WRAPPER)
    result = subprocess.run(
        ["forge", "work", "hea-605", "--tool", "codex"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 2
    assert "scripts/forge-hearth.py dispatch" in result.stderr
    assert "Refusing native" in result.stderr


def test_path_lookup_of_an_unguarded_forge_does_not_refuse(tmp_path):
    # Old behavior: PATH finds a forge that starts work without the dispatch marker.
    stub = tmp_path / "unguarded-forge"
    stub.write_text("#!/bin/sh\necho started-work\nexit 0\n")
    stub.chmod(0o755)
    env = _path_with_forge(tmp_path, stub)
    result = subprocess.run(
        ["forge", "work", "hea-605", "--tool", "codex"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0
    assert "started-work" in result.stdout
    assert "Refusing native" not in result.stderr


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


def test_installed_mac_forge_on_path_refuses_work(tmp_path):
    installed = Path.home() / "hearth-workers/forge/.venv/bin/forge"
    backup = installed.with_name("forge.bak-dispatchshim-20261228")
    if not backup.exists():
        pytest.skip("Mac dispatch shim is not installed")
    env = _path_with_forge(tmp_path, installed)
    result = subprocess.run(
        ["forge", "work", "hea-605", "--tool", "codex"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 2
    assert "scripts/forge-hearth.py dispatch" in result.stderr
