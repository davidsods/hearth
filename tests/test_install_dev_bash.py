"""Bash smoke tests for install-dev.sh / uninstall-dev.sh (pipe + RETURN traps)."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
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


@pytest.mark.parametrize(("engine", "flag"), [("legacy", ""), ("legacy", "1"), ("nb", "")])
def test_install_dev_unprivileged_modes_never_call_sudo(tmp_path, engine, flag):
    home = tmp_path / "home"
    support = home / "Library/Application Support/Hearth"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    marker = tmp_path / "sudo-called"

    def stub(name, body, directory=stubs):
        path = directory / name
        path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    stub("sudo", f"touch {shlex.quote(str(marker))}; exit 99")
    stub("uname", "echo Darwin")
    stub("ollama", "exit 0")
    stub("curl", "exit 0")
    stub("defaults", f'case "$1 $3" in "read hearthEngine") echo {engine};; '
                     '"read hearthNbCutoverEnabled") echo 1;; esac')
    stub("python3", 'if [[ "$*" == "-m hearth_daemon.mac_preflight" ]]; then\n'
         '  echo \'{"chosen_model":"synthetic","can_proceed":true}\'; exit 0\nfi\n'
         f'exec {shlex.quote(sys.executable)} "$@"')
    clone_scripts = home / "hearth/scripts"
    clone_scripts.mkdir(parents=True)
    stub("hearth-nb-bootstrap.sh", 'mkdir -p "$2/venv-nb/bin"\n'
         'touch "$2/venv-nb/bin/python"\nchmod +x "$2/venv-nb/bin/python"', clone_scripts)
    stub("hearth-sync-nb-launch-agent.sh", 'echo "stub nb sync"', clone_scripts)

    proc = _run_bash(INSTALL, env={
        "HOME": str(home),
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "HEARTH_APP_PATH": str(home / "Applications/Hearth.app"),
        "HEARTH_REPO_DIR": str(home / "hearth"),
        "HEARTH_DEVELOPER_INSTALL": "0",
        "HEARTH_INSTALL_MODE": "bundled",
        "HEARTH_INSTALL_DRY_RUN": "0",
        "HEARTH_SKIP_RELEASE_DOWNLOAD": "1",
        "HEARTH_SKIP_OLLAMA_PULL": "1",
        "HEARTH_OLLAMA_SKIP_VARIANT": "1",
        "HEARTH_OPEN_APP": "0",
        "HEARTH_NB_KEYCHAIN_DATA_PROTECTION": flag,
    })
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert not marker.exists()
    assert (support / "install-receipt.json").is_file()
    assert (support / "venv-nb/bin/python").exists() == (engine == "nb")
    assert ("stub nb sync" in proc.stdout) == (engine == "nb")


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
