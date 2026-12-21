"""Uninstall keep-data vs remove-everything using a temporary HOME (Linux-safe)."""

from __future__ import annotations

import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
UNINSTALL = REPO_ROOT / "scripts" / "uninstall-dev.sh"
FAKE_TOKEN = "0000000000:test-fake-token-not-real"


def _fake_hearth_home(base: Path) -> None:
    app_support = base / "Library/Application Support/Hearth"
    data = app_support / "data"
    data.mkdir(parents=True)
    (data / "hearth.db").write_text("sqlite-placeholder", encoding="utf-8")
    nb_data = data / "nb"
    nb_data.mkdir()
    (nb_data / "hearth.db").write_text("nb-placeholder", encoding="utf-8")
    venv_nb = app_support / "venv-nb"
    venv_nb.mkdir()
    (venv_nb / "pyvenv.cfg").write_text("home = /tmp/python\n", encoding="utf-8")
    secrets = app_support / "secrets"
    secrets.mkdir(parents=True)
    (secrets / "telegram-bot-token").write_text(FAKE_TOKEN + "\n", encoding="utf-8")
    (app_support / ".env").write_text(
        f"HEARTH_TELEGRAM_BOT_TOKEN={FAKE_TOKEN}\n",
        encoding="utf-8",
    )
    (app_support / "logs").mkdir(parents=True)
    (app_support / "logs" / "daemon.log").write_text("log\n", encoding="utf-8")
    prefs = base / "Library/Preferences"
    prefs.mkdir(parents=True)
    (prefs / "com.hearth.app.plist").write_text("<?xml version='1.0'?><plist/>", encoding="utf-8")
    agents = base / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "com.hearth.daemon.plist").write_text("plist", encoding="utf-8")
    (agents / "com.hearth.nb.plist").write_text("plist", encoding="utf-8")
    apps = base / "Applications"
    apps.mkdir(parents=True)
    hearth_app = apps / "Hearth.app"
    hearth_app.mkdir()
    (hearth_app / "Contents").mkdir()
    (hearth_app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.hearth.app"}))
    (base / ".hearth").mkdir()
    (base / ".hearth" / "telegram-bot-token").write_text(FAKE_TOKEN + "\n", encoding="utf-8")
    receipt = {
        "receipt_version": 1,
        "app_path": str(hearth_app),
        "clone_dir": str(base / "hearth"),
        "ollama_installed_by_hearth": False,
        "ollama_model_pulled_by_hearth": False,
        "clone_managed_by_hearth": False,
        "brew_python_installed_by_hearth": False,
    }
    (app_support / "install-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")


# A temp HOME does not isolate these: launchctl targets gui/<uid>, osascript/pkill hit the
# running Hearth.app, defaults/ollama/brew touch real user state. Running this suite on a
# dev Mac used to boot out the real com.hearth.daemon and quit Hearth.app (PIP-54).
_HOST_COMMANDS = ("launchctl", "osascript", "pgrep", "pkill", "killall", "ollama", "brew", "defaults", "security")


def _sandboxed_uninstall(dest: Path, protected: Path) -> Path:
    script = dest / "uninstall-dev.sh"
    shutil.copy2(UNINSTALL, script)
    shutil.copytree(UNINSTALL.parent / "lib", dest / "lib", dirs_exist_ok=True)
    lib = dest / "lib/install-receipt.sh"
    lib.write_text(lib.read_text().replace('"/Library/Application Support/Hearth"', shlex.quote(str(protected))))
    return script


def _stub_host_commands(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    log = bin_dir / "calls.log"
    behavior = {
        "pgrep": f'''
case "${{TEST_HEARTH_PROCESS:-stopped}}" in
    stuck) exit 0 ;;
    quitting) ! grep -q '^osascript ' {shlex.quote(str(log))}; exit $? ;;
    *) exit 1 ;;
esac
''',
        "security": '''
status="${TEST_LOGIN_KEYCHAIN_STATUS:-0}"
[ "$status" -eq 0 ] || echo "security: simulated deletion error" >&2
exit "$status"
''',
        "launchctl": '''
label="${TEST_LAUNCHCTL_LABEL:-}"
if [ -n "$label" ]; then
    case "$*" in
        "bootout "*"/$label"|"unload "*"/$label.plist") exit 5 ;;
        "print "*"/$label") exit "${TEST_LAUNCHCTL_PRINT_EXIT:-0}" ;;
    esac
fi
''',
    }
    for name in _HOST_COMMANDS:
        stub = bin_dir / name
        stub.write_text(
            f'#!/bin/sh\necho "{name} $*" >> "{log}"\n{behavior.get(name, "")}exit 0\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)


def _run_uninstall(env: dict[str, str], *args: str, script: Path | None = None) -> subprocess.CompletedProcess[str]:
    merged = {
        **os.environ,
        "HEARTH_UNINSTALL_APP_PATH": "",
        "HEARTH_UNINSTALL_PURGE": "0",
        "HEARTH_NB_KEYCHAIN_DATA_PROTECTION": "0",
        **env,
    }
    stub_root = Path(merged.get("HOME", tempfile.gettempdir())) / ".test-host-stubs"
    _stub_host_commands(stub_root)
    if script is None:
        script = _sandboxed_uninstall(stub_root, stub_root / "system/Hearth")
    merged["PATH"] = f"{stub_root}{os.pathsep}{merged.get('PATH', '')}"
    return subprocess.run(
        ["bash", str(script), *args],
        cwd=REPO_ROOT,
        env=merged,
        text=True,
        capture_output=True,
        timeout=120,
        check=False,
    )


def test_uninstall_never_touches_real_launchd_or_apps() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        _fake_hearth_home(home)
        _run_uninstall({"HOME": str(home)}, "--keep-data", "--yes")
        calls = (home / ".test-host-stubs" / "calls.log").read_text(encoding="utf-8")
        assert "launchctl" in calls  # the stub, not the real launchctl, was used


def test_keep_data_removes_app_and_agent_only():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        _fake_hearth_home(home)
        proc = _run_uninstall({"HOME": str(home)}, "--keep-data", "--yes")
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert "All verification checks passed" in proc.stdout
        assert FAKE_TOKEN not in proc.stdout
        assert not (home / "Applications/Hearth.app").exists()
        assert not (home / "Library/LaunchAgents/com.hearth.daemon.plist").exists()
        assert not (home / "Library/LaunchAgents/com.hearth.nb.plist").exists()
        calls = (home / ".test-host-stubs" / "calls.log").read_text(encoding="utf-8")
        assert "com.hearth.nb" in calls
        assert "com.hearth.daemon" in calls
        assert (home / "Library/Application Support/Hearth/data/hearth.db").is_file()
        assert (home / "Library/Application Support/Hearth/data/nb/hearth.db").is_file()
        assert (home / "Library/Application Support/Hearth/venv-nb/pyvenv.cfg").is_file()
        assert "data/nb" in proc.stdout
        assert "venv-nb" in proc.stdout
        assert (home / "Library/Application Support/Hearth/secrets/telegram-bot-token").is_file()
        assert (home / "Library/Preferences/com.hearth.app.plist").is_file()


def test_uninstall_removes_nb_launch_agent():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        _fake_hearth_home(home)
        proc = _run_uninstall({"HOME": str(home)}, "--keep-data", "--yes")
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert FAKE_TOKEN not in proc.stdout
        assert not (home / "Library/LaunchAgents/com.hearth.nb.plist").exists()
        calls = (home / ".test-host-stubs" / "calls.log").read_text(encoding="utf-8")
        assert "bootout" in calls
        assert "com.hearth.nb" in calls


def test_remove_everything_wipes_data_and_secrets():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        _fake_hearth_home(home)
        proc = _run_uninstall({"HOME": str(home)}, "--remove-everything", "--yes")
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert "All verification checks passed" in proc.stdout
        assert FAKE_TOKEN not in proc.stdout
        assert not (home / "Applications/Hearth.app").exists()
        assert not (home / "Library/LaunchAgents/com.hearth.daemon.plist").exists()
        assert not (home / "Library/LaunchAgents/com.hearth.nb.plist").exists()
        assert not (home / "Library/Application Support/Hearth").exists()
        assert not (home / "Library/Preferences/com.hearth.app.plist").exists()
        assert not (home / ".hearth/telegram-bot-token").exists()


@pytest.mark.parametrize("status", [0, 44, 51])
def test_ordinary_nb_purges_login_keychain(tmp_path, status):
    from hearth_nb.keychain import HEARTH_KEYCHAIN_ITEMS

    home = tmp_path / "home"
    _fake_hearth_home(home)
    support = home / "Library/Application Support/Hearth"
    _update_receipt(home, protected_runtime=False)
    login = home / "Library/Keychains/login.keychain-db"
    login.parent.mkdir()
    login.touch()
    proc = _run_uninstall({
        "HOME": str(home),
        "HEARTH_NB_KEYCHAIN_DATA_PROTECTION": "0",
        "TEST_LOGIN_KEYCHAIN_STATUS": str(status),
    }, "--remove-everything", "--yes")
    calls = (home / ".test-host-stubs/calls.log").read_text().splitlines()
    login_calls = [call for call in calls if call.startswith("security ")]
    assert [tuple(call.split()[3:6:2]) for call in login_calls if " -s " in call] == list(HEARTH_KEYCHAIN_ITEMS)
    assert all(call.endswith(str(login)) for call in login_calls)
    if status == 51:
        assert proc.returncode != 0
        assert "Login Keychain deletion failed (exit 51)" in proc.stderr
        assert "security: simulated deletion error" in proc.stderr
        assert "Hearth uninstall finished" not in proc.stdout
        assert support.is_dir()
    else:
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert "simulated deletion error" not in proc.stderr
        assert not support.exists()


def _update_receipt(home: Path, **updates) -> None:
    path = home / "Library/Application Support/Hearth/install-receipt.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **updates}))


@pytest.mark.parametrize("state", ["loaded-with-plist", "loaded-without-plist", "unloaded"])
def test_uninstall_checks_launch_agent_state_after_failed_bootout(tmp_path, state):
    home = tmp_path / "home"
    _fake_hearth_home(home)
    plist = home / "Library/LaunchAgents/com.hearth.daemon.plist"
    if state == "loaded-without-plist":
        plist.unlink()
    proc = _run_uninstall({
        "HOME": str(home),
        "TEST_LAUNCHCTL_LABEL": "com.hearth.daemon",
        "TEST_LAUNCHCTL_PRINT_EXIT": "113" if state == "unloaded" else "0",
    }, "--keep-data", "--yes")
    calls = (home / ".test-host-stubs/calls.log").read_text()
    assert f"launchctl print gui/{os.getuid()}/com.hearth.daemon" in calls
    assert f"launchctl bootout gui/{os.getuid()}/com.hearth.nb" in calls
    if state == "unloaded":
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert not plist.exists()
    else:
        assert proc.returncode != 0
        assert "LaunchAgent com.hearth.daemon is still loaded" in proc.stderr
        assert "Hearth uninstall finished" not in proc.stdout
        assert (home / "Applications/Hearth.app").is_dir()
        assert plist.exists() == (state == "loaded-with-plist")


@pytest.mark.parametrize("source", ["receipt", "environment"])
def test_uninstall_refuses_unrelated_app_path(tmp_path, source):
    home = tmp_path / "home"
    _fake_hearth_home(home)
    other = tmp_path / "unrelated/Hearth.app/Contents/Info.plist"
    other.parent.mkdir(parents=True)
    other.write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.unrelated.app"}))
    env = {"HOME": str(home)}
    if source == "receipt":
        _update_receipt(home, app_path=str(other.parent.parent))
    else:
        env["HEARTH_UNINSTALL_APP_PATH"] = str(other.parent.parent)
    proc = _run_uninstall(env, "--keep-data", "--yes")
    assert proc.returncode != 0
    assert "unrecognized Hearth app path" in proc.stderr
    assert other.is_file()


def test_uninstall_keeps_unrelated_clone_with_managed_receipt(tmp_path):
    home = tmp_path / "home"
    _fake_hearth_home(home)
    other = tmp_path / "unrelated"
    (other / ".git").mkdir(parents=True)
    _update_receipt(home, clone_dir=str(other), clone_managed_by_hearth=True)
    proc = _run_uninstall({"HOME": str(home), "HEARTH_UNINSTALL_REMOVE_CLONE": "1"}, "--remove-everything", "--yes")
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "unrecognized installer clone path" in proc.stderr
    assert other.is_dir()


@pytest.mark.parametrize("mode", [
    "keep-data", "keep-then-purge", "remove-everything", "purge-error", "unsafe-runtime",
    "symlink-host", "symlink-helper-bundle", "nonregular-host", "stuck-app",
])
def test_uninstall_protected_runtime_and_keychain(tmp_path, mode):
    from hearth_nb.keychain import HEARTH_KEYCHAIN_ITEMS

    home = tmp_path / "home"
    _fake_hearth_home(home)
    app = home / "Applications/Hearth.app"
    support = home / "Library/Application Support/Hearth"
    protected = tmp_path / "protected/Hearth"
    runtime = protected / "releases/1.0-1-deadbeef"
    runtime.mkdir(parents=True)
    (runtime / "release.json").write_text("{}")

    script = _sandboxed_uninstall(tmp_path, protected)
    if mode == "unsafe-runtime":
        unrelated = tmp_path / "unrelated"
        runtime.parent.rename(unrelated)
        runtime.parent.symlink_to(unrelated, target_is_directory=True)
    stubs = home / ".test-host-stubs"
    stubs.mkdir()
    releases = shlex.quote(str(runtime.parent))
    for name, command in {
        "uname": "echo Darwin",
        "stat": f'[[ "$*" == "-f %u "{releases} ]] && echo 0',
        "sudo": f'[[ "$*" == "/bin/rm -rf "{releases} ]] || exit 99\n'
                f'echo "sudo remove releases" >> {shlex.quote(str(stubs / "calls.log"))}\nexec "$@"',
    }.items():
        stub = stubs / name
        stub.write_text(f"#!/bin/bash\n{command}\n")
        stub.chmod(0o755)

    host = app / "Contents/Helpers/HearthNBHost.app/Contents/MacOS/HearthNBHost"
    host.parent.mkdir(parents=True)
    runner = tmp_path / "signed-host-stub.py"
    runner.write_text(f'''\
import sys
from pathlib import Path

sys.path.insert(0, {str(REPO_ROOT / 'hearth-nb/src')!r})
sys.path.insert(0, {str(REPO_ROOT / 'hearth-nb/tests')!r})
from hearth_nb.__main__ import main
from hearth_nb.keychain import security_framework
from test_hearth_nb_keychain import FakeDataProtectionSecurity

assert Path({str(app)!r}).is_dir()
assert Path({str(runtime)!r}).is_dir()
assert Path({str(support)!r}).is_dir()

class StubSecurity(FakeDataProtectionSecurity):
    def SecItemDelete(self, query):
        assert query[self.kSecUseDataProtectionKeychain] is True
        service, account = query[self.kSecAttrService], query[self.kSecAttrAccount]
        with Path({str(stubs / 'calls.log')!r}).open('a') as calls:
            print(f'DP {{service}} {{account}}', file=calls)
        return -34018 if {mode == 'purge-error'!r} else -25300

security_framework._security_bindings = lambda _: StubSecurity()
main()
''')
    host.write_text(f'#!/bin/bash\nexec {shlex.quote(sys.executable)} {shlex.quote(str(runner))} "$@"\n')
    host.chmod(0o755)
    if mode in {"symlink-host", "symlink-helper-bundle"}:
        link = host if mode == "symlink-host" else host.parents[2]
        external = tmp_path / link.name
        link.rename(external)
        link.symlink_to(external, target_is_directory=external.is_dir())
    elif mode == "nonregular-host":
        host.unlink()
        host.mkdir()
    keep_first = mode in {"keep-data", "keep-then-purge"}
    env = {
        "HOME": str(home), "HEARTH_NB_KEYCHAIN_DATA_PROTECTION": "0", "HEARTH_UNINSTALL_PURGE": "1",
        "TEST_HEARTH_PROCESS": "stuck" if mode == "stuck-app" else "quitting",
    }
    proc = _run_uninstall(env, "--keep-data" if keep_first else "--remove-everything",
                          "--yes", script=script)
    calls = (stubs / "calls.log").read_text().splitlines()
    if keep_first:
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert not app.exists()
        assert support.exists() and runtime.exists()
        assert all(not call.startswith(("DP ", "security ", "sudo ")) for call in calls)
        if mode == "keep-data":
            return
        proc = _run_uninstall(env, "--remove-everything", "--yes", script=script)
        calls = (stubs / "calls.log").read_text().splitlines()

    dp_calls = [call for call in calls if call.startswith("DP ")]
    if mode in {"symlink-host", "symlink-helper-bundle", "nonregular-host", "stuck-app"}:
        assert proc.returncode == 1
        assert not dp_calls
        assert app.exists() and support.exists() and runtime.exists()
        assert all(not call.startswith("security ") for call in calls)
        if mode == "stuck-app":
            assert "Hearth.app is still running" in proc.stderr
            assert 'osascript -e quit app "Hearth"' in calls
            assert any(call.startswith("pkill -x ") for call in calls)
            assert not any(call.startswith("launchctl ") for call in calls)
        elif mode == "nonregular-host":
            assert "Data protection Keychain purge failed" in proc.stderr
        else:
            assert "Refusing unsafe HearthNBHost path" in proc.stderr
        return
    if mode == "keep-then-purge":
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert "Signed HearthNBHost is absent" in proc.stderr
        assert "Data protection Keychain items could not be purged" in proc.stderr
        assert not dp_calls
        assert not support.exists() and not runtime.parent.exists()
        assert [tuple(call.split()[3:6:2]) for call in calls if call.startswith("security ") and " -s " in call] == list(HEARTH_KEYCHAIN_ITEMS)
        return

    assert dp_calls == [f"DP {service} {account}" for service, account in HEARTH_KEYCHAIN_ITEMS], proc.stderr
    assert calls.index('osascript -e quit app "Hearth"') < calls.index(dp_calls[0])
    for label in ("com.hearth.nb", "com.hearth.daemon"):
        assert any(call.startswith("launchctl bootout ") and call.endswith(f"/{label}")
                   for call in calls[:calls.index(dp_calls[0])])
    if mode == "purge-error":
        assert proc.returncode == 1
        assert "Data protection Keychain purge failed" in proc.stderr
        assert app.exists() and support.exists() and runtime.exists()
        assert all(not call.startswith("security ") for call in calls)
        return
    if mode == "unsafe-runtime":
        assert proc.returncode != 0
        assert "unsafe protected runtime path" in proc.stderr
        assert (unrelated / runtime.name / "release.json").is_file()
        return

    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert not app.exists() and not support.exists() and not protected.joinpath("releases").exists()
    login_calls = [call for call in calls if call.startswith("security ")]
    assert calls.index(dp_calls[-1]) < calls.index(login_calls[0])
    assert [tuple(call.split()[3:6:2]) for call in login_calls if " -s " in call] == list(HEARTH_KEYCHAIN_ITEMS)
    if os.geteuid() != 0:
        assert calls.index(login_calls[-1]) < calls.index("sudo remove releases")


def test_plan_only_prints_paths_without_deleting():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        _fake_hearth_home(home)
        proc = _run_uninstall(
            {"HOME": str(home)},
            "--keep-data",
            "--plan",
            "--yes",
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert "Will remove" in proc.stdout
        assert "data/nb" in proc.stdout
        assert "venv-nb" in proc.stdout
        assert (home / "Library/Application Support/Hearth/data/hearth.db").is_file()
        assert (home / "Library/Application Support/Hearth/data/nb").is_dir()


def test_remove_everything_plan_ignores_orphan_clone_marker():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        _fake_hearth_home(home)
        clone = home / "hearth"
        clone.mkdir(parents=True)
        (clone / ".hearth-installer-managed").write_text("2020-01-01T00:00:00Z\n", encoding="utf-8")
        proc = _run_uninstall(
            {"HOME": str(home)},
            "--remove-everything",
            "--plan",
            "--yes",
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert "Installer clone" not in proc.stdout


def test_uninstall_script_shellcheck_regression():
    text = UNINSTALL.read_text(encoding="utf-8")
    assert "hearth-uninstall-lib.sh" in text
    assert "--keep-data" in text
    assert "--remove-everything" in text
    lib = (REPO_ROOT / "scripts/lib/hearth-uninstall-lib.sh").read_text(encoding="utf-8")
    assert "hearth_uninstall_verify_results" in lib
