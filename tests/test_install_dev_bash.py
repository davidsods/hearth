"""Bash smoke tests for install-dev.sh / uninstall-dev.sh (pipe + RETURN traps)."""

from __future__ import annotations

import json
import os
import plistlib
import shlex
import shutil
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


@pytest.mark.parametrize(("engine", "flag", "fail_at"), [
    ("legacy", "", ""), ("legacy", "1", ""), ("nb", "", ""), ("nb", "1", ""),
    ("nb", "1", "-d"), ("nb", "1", "-S"),
])
def test_install_dev_selects_daemon_mode(tmp_path, engine, flag, fail_at):
    home = tmp_path / "home"
    support = home / "Library/Application Support/Hearth"
    app = home / "Applications/Hearth.app"
    receipt_path = support / "install-receipt.json"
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
    stub("hearth-sync-nb-launch-agent.sh", 'echo "stub nb sync: $DAEMON_MODE"', clone_scripts)

    protected = engine == "nb" and flag == "1"
    script = INSTALL
    if protected:
        protected_root = tmp_path / "system/Hearth"
        release = "1.0-1-deadbeef"
        runtime = protected_root / "releases" / release
        staged = support / "releases" / release
        staged.mkdir(parents=True)
        (staged / "release.json").write_text(json.dumps({"runtime_dir": str(staged)}))
        bundle = app / "Contents/Resources/hearth-nb/scripts"
        bundle.mkdir(parents=True)
        stub("hearth-nb-bootstrap-bundled.sh", f"echo {shlex.quote(str(staged))}", bundle)
        stub("hearth-sync-nb-launch-agent.sh",
             f'[[ "$HEARTH_APP_PATH" == {shlex.quote(str(app))} ]] || exit 99\n'
             'echo "bundled nb sync: $DAEMON_MODE"', bundle)
        host_dir = app / "Contents/Helpers/HearthNBHost.app/Contents/MacOS"
        host_dir.mkdir(parents=True)
        stub("HearthNBHost", '[[ "$2" == --check && "${1##*/}" == "$HEARTH_RELEASE_ID" ]] || exit 99\n'
             'echo "host checked $1"', host_dir)

        # Run the real install flow with a temporary system path and a stub for the privileged writes.
        receipt_flag = 'import json, sys; print(json.load(open(sys.argv[1]))["protected_runtime"])'
        stub("install", f'flag="$(python3 -c {shlex.quote(receipt_flag)} {shlex.quote(str(receipt_path))})"\n'
             '[[ "$flag" == False ]] || exit 98\n'
             f'[[ "$1" != {shlex.quote(fail_at)} ]] || exit 97\n'
             'dest="${!#}"\ncase "$1" in\n'
             '  -d) mkdir -p "$dest" ;;\n'
             '  -S) cat > "$dest" ;;\n'
             '  *) exit 99 ;;\nesac')
        stub("sudo", f'touch {shlex.quote(str(marker))}\n'
             f'[[ "$1" == {shlex.quote(str(stubs / "install"))} ]] && exec "$@"\nexit 99')
        script = tmp_path / "install-dev.sh"
        script.write_text(INSTALL.read_text().replace("/usr/bin/install", shlex.quote(str(stubs / "install"))))
        shutil.copytree(INSTALL.parent / "lib", tmp_path / "lib")
        lib = tmp_path / "lib/install-receipt.sh"
        lib.write_text(lib.read_text().replace('"/Library/Application Support/Hearth"', shlex.quote(str(protected_root))))
        if fail_at == "-S":
            receipt_path.write_text(json.dumps({"protected_runtime": True}))

    proc = _run_bash(script, env={
        "HOME": str(home),
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "HEARTH_APP_PATH": str(app),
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
    assert marker.exists() == (protected and os.geteuid() != 0)
    receipt = json.loads(receipt_path.read_text())
    if fail_at:
        assert proc.returncode == 97, proc.stderr or proc.stdout
        assert receipt["protected_runtime"] is False
        assert not (runtime / "release.json").exists()
        assert "nb sync:" not in proc.stdout
        return

    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert receipt["protected_runtime"] is protected
    assert (support / "venv-nb/bin/python").exists() == (engine == "nb" and not protected)
    assert ("stub nb sync" in proc.stdout) == (engine == "nb" and not protected)
    if protected:
        assert [line for line in proc.stdout.splitlines() if line.startswith("host checked ")] == [
            f"host checked {staged}", f"host checked {runtime}",
        ]
        assert "bundled nb sync: nb-protected" in proc.stdout
        assert json.loads((runtime / "release.json").read_text())["runtime_dir"] == str(runtime)


@pytest.mark.parametrize(("name", "bundle_id", "replace"), [
    ("no-extension", "com.hearth.app", False),
    ("Hearth.app", "com.unrelated.app", False),
    ("Renamed.app", "com.hearth.app", True),
])
def test_install_dev_replaces_only_a_hearth_app(tmp_path, name, bundle_id, replace):
    app = tmp_path / name
    info = app / "Contents/Info.plist"
    info.parent.mkdir(parents=True)
    info.write_bytes(plistlib.dumps({"CFBundleIdentifier": bundle_id}))
    # Load the installer functions without the rest of the install entrypoint.
    script = '''
source "$1"
quit_hearth_app_before_replace() { :; }
ditto() {
  if [[ "$1" == -x ]]; then mkdir -p "$4/Hearth.app"; else mkdir -p "$2"; fi
}
xattr() { :; }
install_hearth_app_from_zip "$2"
'''
    source = INSTALL.read_text()
    entrypoint = 'main "$@"\n'
    assert source.endswith(entrypoint)
    installer = tmp_path / "install-dev.sh"
    installer.write_text(source.removesuffix(entrypoint))
    shutil.copytree(INSTALL.parent / "lib", tmp_path / "lib")
    proc = subprocess.run(
        ["bash", "-c", script, "bash", str(installer), str(tmp_path / "release.zip")],
        env={**os.environ, "HEARTH_APP_PATH": str(app)}, text=True, capture_output=True, check=False,
    )
    assert (proc.returncode == 0) is replace, proc.stderr or proc.stdout
    assert app.is_dir()
    assert info.exists() is not replace
    if not replace:
        assert "unrecognized Hearth app path" in proc.stderr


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
