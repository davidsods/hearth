"""Bash smoke tests for install-dev.sh / uninstall-dev.sh (pipe + RETURN traps)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

# Installer dry runs may clone the repo; _run_bash has its own 600s limit.
pytestmark = pytest.mark.timeout(630)

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL = REPO_ROOT / "scripts" / "install-dev.sh"
UNINSTALL = REPO_ROOT / "scripts" / "uninstall-dev.sh"
TRAP_REGRESSION = REPO_ROOT / "tests" / "bash" / "return_trap_regression.sh"


def _run_bash(script: Path, *, env: dict[str, str] | None = None, stdin_pipe: bool = False) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, **(env or {})}
    if stdin_pipe:
        return subprocess.run(
            ["bash"],
            input=script.read_text(encoding="utf-8"),
            text=True,
            cwd=REPO_ROOT,
            env=merged,
            capture_output=True,
            timeout=600,
            check=False,
        )
    return subprocess.run(
        ["bash", str(script)],
        text=True,
        cwd=REPO_ROOT,
        env=merged,
        capture_output=True,
        timeout=600,
        check=False,
    )


def test_return_trap_regression_bash_script():
    assert TRAP_REGRESSION.is_file()
    proc = subprocess.run(
        ["bash", str(TRAP_REGRESSION)],
        text=True,
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_install_dev_checkout_dry_run():
    proc = _run_bash(INSTALL, env={"HEARTH_INSTALL_DRY_RUN": "1"})
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "Dry run complete" in proc.stdout
    assert "install receipt records ollama_installed_by_hearth" in proc.stdout
    assert "BASH_SOURCE" not in (proc.stderr or "")
    assert "unbound variable" not in (proc.stderr or "")


def test_uninstall_dev_checkout_dry_run():
    proc = _run_bash(UNINSTALL, env={"HEARTH_UNINSTALL_DRY_RUN": "1"})
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "receipt path:" in proc.stdout


def test_install_dev_piped_dry_run_when_token_present():
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return
    sha = os.environ.get("GITHUB_SHA", "")
    env = {
        "HEARTH_INSTALL_DRY_RUN": "1",
        "GITHUB_TOKEN": token,
    }
    if sha:
        env["HEARTH_GITHUB_REF"] = sha
    proc = _run_bash(INSTALL, env=env, stdin_pipe=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "Dry run complete" in proc.stdout


def test_uninstall_dev_piped_dry_run_when_token_present():
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return
    sha = os.environ.get("GITHUB_SHA", "")
    env = {
        "HEARTH_UNINSTALL_DRY_RUN": "1",
        "GITHUB_TOKEN": token,
    }
    if sha:
        env["HEARTH_GITHUB_REF"] = sha
    proc = _run_bash(UNINSTALL, env=env, stdin_pipe=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "Dry run: uninstall libraries loaded" in proc.stdout