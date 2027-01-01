"""Hearth.app hearth-nb LaunchAgent assets (HEA-159)."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import plistlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
HOST = "Contents/Helpers/HearthNBHost.app/Contents/MacOS/HearthNBHost"


@pytest.fixture
def pinned_app(tmp_path):
    if sys.platform != "darwin":
        pytest.skip("requires the native macOS daemon host")
    tmp_path = tmp_path.resolve()
    app = tmp_path / "Hearth's Test.app"
    contents = app / "Contents"
    bundle = contents / "Resources/hearth-nb"
    support = tmp_path / "Application Support/Hearth"
    host = app / HOST
    host.parent.mkdir(parents=True)
    shutil.copytree(SCRIPTS / "lib", bundle / "scripts/lib")
    shutil.copy2(SCRIPTS / "hearth-nb-bootstrap-bundled.sh", bundle / "scripts")
    wheel = bundle / "wheels/hearth_nb-test.whl"
    wheel.parent.mkdir()
    wheel.write_bytes(b"hermetic wheel")
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    info = contents / "Info.plist"
    info.write_bytes(plistlib.dumps({"CFBundleShortVersionString": "1.2.3", "CFBundleVersion": "42"}))
    manifest = bundle / "manifest.json"
    manifest.write_text(json.dumps({
        "hearth_nb_wheel": wheel.name, "hearth_nb_wheel_sha256": digest,
    }))
    release = f"1.2.3-42-{hashlib.sha256(manifest.read_bytes()).hexdigest()[:8]}"
    (bundle / "requirements.hashes.lock").touch()
    arch = platform.machine()
    python = bundle / f"python-{arch}/bin/python3"
    python.parent.mkdir(parents=True)
    python.write_text(
        '#!/bin/bash\ncase " $* " in *" hearth_nb "*) exit 0;; esac\n'
        f'exec {shlex.quote(sys.executable)} "$@"\n'
    )
    python.chmod(0o755)
    subprocess.run([
        "clang", "-x", "objective-c", "-fobjc-arc", "-arch", "arm64", "-arch", "x86_64",
        "-Wall", "-Wextra", "-Werror", "-framework", "Foundation",
        SCRIPTS / "hearth-nb-host.c", "-o", host,
    ], check=True, capture_output=True, text=True)
    fake_python = tmp_path / "fake-python.c"
    fake_python.write_text("""
#include <stdio.h>
#include <stdlib.h>
#include <wchar.h>
__attribute__((constructor)) static void check_environment(void) {
    if (getenv("__PYVENV_LAUNCHER__") || getenv("PYTHONHOME") || getenv("PYTHONPATH")) {
        abort();
    }
}
wchar_t *Py_DecodeLocale(const char *s, size_t *n) {
    (void)s;
    (void)n;
    static wchar_t home[] = L"fake home";
    return home;
}
void Py_SetPythonHome(const wchar_t *path) { (void)path; }
int Py_BytesMain(int argc, char **argv) {
    if (argc == 8) printf("started %s %s\\n", argv[argc - 2], argv[argc - 1]);
    else printf("started %s\\n", argv[argc - 1]);
    return 0;
}
""")
    dylib = python.parent.parent / "lib/libpython3.12.dylib"
    dylib.parent.mkdir()
    subprocess.run(["clang", "-dynamiclib", "-Wall", "-Wextra", "-Werror", fake_python, "-o", dylib], check=True)
    env = {
        "HOME": str(tmp_path),
        "PATH": os.environ["PATH"],
        "HEARTH_APP_SUPPORT": str(support),
        "HEARTH_APP_PATH": str(app),
        "HEARTH_SYNC_LAUNCH_AGENT_LOAD": "0",
    }
    runtime = support / "releases" / release
    return env, support, runtime, info, manifest


def _sync_pinned_app(env):
    return subprocess.run(
        ["bash", SCRIPTS / "hearth-sync-nb-launch-agent.sh"],
        env=env, check=False, capture_output=True, text=True,
    )


def test_release_pinned_launch_agent_and_bootstrap(pinned_app):
    env, support, runtime, _, _ = pinned_app
    support.mkdir(parents=True)
    # Pinning values are supplied by launchd/the wrapper, independent of dotenv.
    (support / ".env").write_text("HEARTH_RELEASE_ID=stale\nHEARTH_RUNTIME_DIR=/incorrect\n")
    sync = _sync_pinned_app(env)
    assert sync.returncode == 0, sync.stderr
    stamp = runtime / "release.json"
    assert json.loads(stamp.read_text()) == {
        "release_id": runtime.name, "bundle_short_version": "1.2.3", "bundle_version": "42",
        "hearth_nb_wheel_sha256": hashlib.sha256(b"hermetic wheel").hexdigest(), "runtime_dir": str(runtime),
    }
    mtime = stamp.stat().st_mtime_ns
    retry = _sync_pinned_app(env)
    assert retry.returncode == 0, retry.stderr
    assert stamp.stat().st_mtime_ns == mtime
    assert list(runtime.parent.iterdir()) == [runtime]
    plist = Path(env["HOME"]) / "Library/LaunchAgents/com.hearth.nb.plist"
    job = plistlib.loads(plist.read_bytes())
    wrapper = Path(job["ProgramArguments"][0])
    assert job["AssociatedBundleIdentifiers"] == ["com.hearth.app"]
    assert job["EnvironmentVariables"]["HEARTH_RELEASE_ID"] == runtime.name
    assert job["EnvironmentVariables"]["HEARTH_RUNTIME_DIR"] == str(runtime)
    assert runtime.name in wrapper.read_text()
    assert str(runtime) in wrapper.read_text().replace("\\ ", " ")
    assert "/current" not in plist.read_text()
    assert "/current" not in wrapper.read_text()
    proc = subprocess.run(
        [wrapper], env=env | job["EnvironmentVariables"], capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "started telegram\n"


@pytest.mark.parametrize("key", [
    "bundle_short_version", "bundle_version", "hearth_nb_wheel_sha256",
    "release_id", "runtime_dir", "environment", "missing", "malformed", "info", "manifest",
])
def test_launch_refuses_mismatched_release_before_python(pinned_app, key):
    env, support, runtime, info, manifest = pinned_app
    sync = _sync_pinned_app(env)
    assert sync.returncode == 0, sync.stderr
    stamp = runtime / "release.json"
    env["HEARTH_RELEASE_ID"] = runtime.name
    if key == "environment":
        env["HEARTH_RELEASE_ID"] = "stale"
    elif key == "missing":
        stamp.unlink()
    elif key == "malformed":
        stamp.write_text('{"release_id":')
    elif key == "info":
        data = plistlib.loads(info.read_bytes())
        info.write_bytes(plistlib.dumps(data | {"CFBundleVersion": "43"}))
    elif key == "manifest":
        data = json.loads(manifest.read_text())
        manifest.write_text(json.dumps(data | {"hearth_nb_wheel_sha256": data["hearth_nb_wheel_sha256"][:8] + "0" * 56}))
    else:
        stamp.write_text(json.dumps(json.loads(stamp.read_text()) | {key: "stale"}))
    proc = subprocess.run(
        [support / "bin/hearth-nb-launch"], env=env, capture_output=True, text=True,
    )
    assert proc.returncode != 0
    assert "HearthNBHost:" in proc.stderr
    assert "release identity mismatch" in proc.stderr or "missing or malformed release.json" in proc.stderr
    assert "started" not in proc.stdout


@pytest.mark.parametrize("entry", ["release", "releases", "stamp", "support", "fifo"])
def test_host_rejects_symlinks_and_nonregular_stamp(pinned_app, entry):
    env, support, runtime, *_ = pinned_app
    sync = _sync_pinned_app(env)
    assert sync.returncode == 0, sync.stderr
    stamp = runtime / "release.json"
    if entry == "fifo":
        stamp.unlink()
        os.mkfifo(stamp)
    else:
        path = {"release": runtime, "releases": runtime.parent, "stamp": stamp, "support": support}[entry]
        target = path.rename(path.with_name(path.name + "-moved"))
        path.symlink_to(target)
    host = Path(env["HEARTH_APP_PATH"]) / HOST
    for args in ([], ["--check"], ["doctor"], ["status"]):
        proc = subprocess.run([host, runtime, *args], env=env | {"HEARTH_RELEASE_ID": runtime.name},
                              capture_output=True, text=True, timeout=10)
        assert proc.returncode != 0
        assert "HearthNBHost:" in proc.stderr
        assert "started" not in proc.stdout


def test_host_strips_python_environment_before_loading_python(pinned_app):
    env, _, runtime, *_ = pinned_app
    sync = _sync_pinned_app(env)
    assert sync.returncode == 0, sync.stderr
    host = Path(env["HEARTH_APP_PATH"]) / HOST
    proc = subprocess.run([host, runtime], capture_output=True, text=True, env=env | {
        "HEARTH_RELEASE_ID": runtime.name,
        "__PYVENV_LAUNCHER__": "/external-venv/bin/python",
        "PYTHONHOME": "/external-venv",
        "PYTHONPATH": "/external-venv/site-packages",
    })
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "started telegram\n"


@pytest.mark.parametrize("command", ["list-items", "purge-data-protection"])
def test_host_runs_keychain_maintenance_without_release_stamp(pinned_app, command):
    env, _, runtime, *_ = pinned_app
    host = Path(env["HEARTH_APP_PATH"]) / HOST
    assert not runtime.exists()
    proc = subprocess.run([host, "keychain", command], env=env, capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == f"started keychain {command}\n"


def test_manifest_bytes_change_release_even_with_same_wheel(pinned_app):
    env, _, runtime, _, manifest = pinned_app
    sync = _sync_pinned_app(env)
    assert sync.returncode == 0, sync.stderr
    original = manifest.read_bytes()
    modified = original + b"\n"
    assert json.loads(original) == json.loads(modified)
    assert "release_id" not in json.loads(modified)
    manifest.write_bytes(modified)
    sync = _sync_pinned_app(env)
    assert sync.returncode == 0, sync.stderr
    upgraded = runtime.with_name(f"1.2.3-42-{hashlib.sha256(modified).hexdigest()[:8]}")
    assert upgraded != runtime
    assert {p.name for p in runtime.parent.iterdir()} == {runtime.name, upgraded.name}


def test_release_remains_valid_after_app_moves(pinned_app):
    env, support, runtime, *_ = pinned_app
    sync = _sync_pinned_app(env)
    assert sync.returncode == 0, sync.stderr
    stamp = runtime / "release.json"
    before = stamp.stat().st_mtime_ns
    moved = Path(env["HEARTH_APP_PATH"]).rename(support.parent / "Renamed Hearth.app")
    sync = _sync_pinned_app(env | {"HEARTH_APP_PATH": str(moved)})
    assert sync.returncode == 0, sync.stderr
    assert stamp.stat().st_mtime_ns == before
    proc = subprocess.run([support / "bin/hearth-nb-launch"], env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "started telegram\n"


def test_release_launch_sources_do_not_resolve_current():
    for relative in (
        "scripts/hearth-sync-nb-launch-agent.sh", "scripts/hearth-nb-bootstrap-bundled.sh",
        "scripts/com.hearth.nb.plist.template", "scripts/package-bundled-daemon.sh",
        "HearthApp/Hearth/DaemonManager.swift",
    ):
        source = (REPO / relative).read_text()
        assert "/current" not in source
        assert '"current"' not in source


def test_nb_production_plist_template_paths() -> None:
    plist = (REPO / "scripts/com.hearth.nb.plist.template").read_text(encoding="utf-8")
    assert "com.hearth.nb" in plist
    assert "com.hearth.daemon" not in plist
    assert "__HEARTH_LAUNCH_WRAPPER__" in plist
    assert "hearth-nb.stdout.log" in plist
    assert "HEARTH_DATA_DIR" in plist
    assert "__HEARTH_DATA_DIR__" in plist
    assert "<key>SuccessfulExit</key>" in plist
    assert "<key>KeepAlive</key>\n\t<true/>" not in plist
    swift = (REPO / "HearthApp/Hearth/DaemonManager.swift").read_text(encoding="utf-8")
    start = swift.index("private func nbLaunchAgentPlistData")
    end = swift.index("private func renderNbLaunchAgentPlist", start)
    assert '"SuccessfulExit": false' in swift[start:end]


def test_nb_bootstrap_script_uses_separate_venv() -> None:
    script = (REPO / "scripts/hearth-nb-bootstrap.sh").read_text(encoding="utf-8")
    assert "venv-nb" in script
    assert "requirements.hashes.lock" in script
    assert 'install --no-deps -e "${NB_PKG}"' in script


def test_swift_engine_store_key_documented() -> None:
    swift = (REPO / "HearthApp/Hearth/HearthEngineStore.swift").read_text(encoding="utf-8")
    assert 'userDefaultsKey = "hearthEngine"' in swift
    assert 'userDefaultsKey = "hearthNbCutoverEnabled"' in swift
    assert "effectiveKind" in swift
    assert "case legacy" in swift
    assert "case nb" in swift


def test_bootstrap_script_runs_cutover_guard() -> None:
    script = (REPO / "scripts/hearth-nb-bootstrap.sh").read_text(encoding="utf-8")
    assert "hearth_nb.bootstrap_guard" in script
    assert "guard_status}\" -eq 5" in script or '[[ "${guard_status}" -eq 5 ]]' in script
    assert "no Telegram bot token is configured" in script


def _nb_launch_wrapper_source() -> str:
    swift = (REPO / "HearthApp/Hearth/DaemonManager.swift").read_text(encoding="utf-8")
    start = swift.index("private func ensureNbLaunchWrapper")
    end = swift.index("private func launchAgentPlistData", start)
    return swift[start:end]


def test_bootstrap_script_sources_app_support_env_then_unsets_cutover() -> None:
    script = (REPO / "scripts/hearth-nb-bootstrap.sh").read_text(encoding="utf-8")
    lib = (REPO / "scripts/lib/hearth-nb-cutover-env.sh").read_text(encoding="utf-8")
    assert "hearth_nb_source_dotenv_for_cutover" in script
    assert "unset HEARTH_NB_CUTOVER" in lib
    source_idx = script.index("hearth_nb_source_dotenv_for_cutover")
    guard_idx = script.index("hearth_nb.bootstrap_guard")
    assert source_idx < guard_idx
    # The interpreter used for the guard is chosen before .env can change PATH.
    assert script.index("GUARD_PYTHON") < source_idx


def test_nb_launch_wrapper_reads_env_without_sourcing_it() -> None:
    section = _nb_launch_wrapper_source()
    assert "source " not in section
    assert '"${SUP}/.env"' in section
    assert "literal KEY=value" in section
    assert "unset HEARTH_NB_CUTOVER" in section
    assert "unset HEARTH_NB_TEST_DAEMON" in section
    assert "unset HEARTH_NB_MAIL_FIXTURE" in section
    assert "HEARTH_NB_MAIL_FIXTURE" in section
    assert "unset HEARTH_NB_RESEARCH_FIXTURE" in section
    assert "|HEARTH_NB_RESEARCH_FIXTURE|" in section
    assert section.index('"${SUP}/.env"') < section.index("unset HEARTH_NB_CUTOVER")
    assert section.index("unset HEARTH_NB_CUTOVER") < section.index(
        'exec "${SUP}/venv-nb/bin/python"'
    )
    assert 'export HEARTH_DATA_DIR="${SUP}/data"' in section
    assert "/data/nb" not in section
    assert section.index("HEARTH_DATA_DIR") < section.index('exec "${SUP}/venv-nb/bin/python"')


def test_pip_and_wheel_versions_are_pinned() -> None:
    for relative in (
        "scripts/hearth-nb-bootstrap.sh",
        "scripts/hearth-nb-bootstrap-bundled.sh",
        "scripts/hearth-daemon-bootstrap.sh",
        "scripts/hearth-daemon-bootstrap-bundled.sh",
    ):
        script = (REPO / relative).read_text(encoding="utf-8")
        assert "pip==26.3" in script, relative
        assert "wheel==0.48.0" in script, relative
        assert "install --upgrade pip wheel" not in script, relative


def test_daemon_manager_switch_and_rollback_are_exclusive() -> None:
    swift = (REPO / "HearthApp/Hearth/DaemonManager.swift").read_text(encoding="utf-8")
    load_start = swift.index("func loadLaunchAgent()")
    load_end = swift.index("func stopEnginesThatDoNotMatchSelection()", load_start)
    load = swift[load_start:load_end]
    cutover_marker = (
        "if engine.kind == .nb {\n"
        "                try await stopAndUnloadLaunchAgent(label: HearthEngineConfig.legacyLaunchAgentLabel)"
    )
    nb_cutover = load[load.index(cutover_marker) :]
    bootstrap_at = load.index("try await bootstrapLaunchAgentWithRetry(plistURL: plistURL, label: engine.launchAgentLabel)")
    stable_marker = "try await waitForStableProcess(label: engine.launchAgentLabel)"
    legacy_at = nb_cutover.index(
        "try await stopAndUnloadLaunchAgent(label: HearthEngineConfig.legacyLaunchAgentLabel)"
    ) + load.index(cutover_marker)
    stable_at = nb_cutover.index(stable_marker) + load.index(cutover_marker)
    verify_at = load.rindex("verifyOnlyOneEngineLoaded")
    assert stable_at > bootstrap_at
    assert legacy_at > bootstrap_at
    assert legacy_at < stable_at
    assert verify_at > stable_at
    rollback = swift[swift.index("func rollbackToLegacyEngine") : swift.index("func rollbackNbEngineIfCutoverOff")]
    assert "nbLaunchAgentLabel" in rollback
    assert "stopAndUnloadLaunchAgent" in rollback
    peer = swift[swift.index("func unloadPeerEngineIfLoaded") : swift.index("func verifyOnlyOneEngineLoaded")]
    assert "HearthNbCutoverStore.isEnabled() else { return }" not in peer
    assert "removeItem" in swift[swift.index("func stopAndUnloadLaunchAgent") : swift.index("func enforceExclusiveEngine")]


def test_engine_store_tests_do_not_write_userdefaults_standard() -> None:
    text = (REPO / "HearthApp/HearthTests/HearthEngineStoreTests.swift").read_text(encoding="utf-8")
    assert "UserDefaults.standard" not in text
    assert 'suiteName: suiteName' in text or "suiteName" in text
    assert "HearthEngineStoreTests" in text


def test_app_launch_does_not_turn_cutover_on() -> None:
    swift = (REPO / "HearthApp/Hearth/AppState.swift").read_text(encoding="utf-8")
    store = (REPO / "HearthApp/Hearth/HearthEngineStore.swift").read_text(encoding="utf-8")
    install = (REPO / "scripts/install-dev.sh").read_text(encoding="utf-8")
    assert "applyFactoryDefaultsIfNeeded" not in swift
    assert "stopUnselectedEnginesAtLaunch" in swift
    assert "applyFactoryDefaultsIfNeeded" not in store
    assert "return .legacy" in store
    assert "hearthNbCutoverEnabled -bool true" not in install
    assert "hearthEngine -string nb" not in install
    assert "unload_legacy_daemon_for_nb_upgrade" not in install
    assert "hearthEngine" not in (REPO / "HearthApp/Hearth/HearthSettingsView.swift").read_text(encoding="utf-8")


def test_app_doctor_checks_nb_before_legacy_doctor() -> None:
    swift = (REPO / "HearthApp/Hearth/DaemonManager.swift").read_text(encoding="utf-8")
    start = swift.index("func runDoctor()")
    body = swift[start : swift.index("func runStatus()", start)]
    assert 'nbCommand("doctor")' in body
    assert '"-m", "hearth_daemon", "--doctor"' in body
    assert body.index('nbCommand("doctor")') < body.index("hearth_daemon")
    invocation = swift[swift.index("private func nbCommand"):swift.index("func bootstrapEnvironment")]
    assert "return (nbHost, [pin.runtime.path, command])" in invocation
    assert '["-m", "hearth_nb", command]' in invocation


def test_settings_view_has_no_engine_toggle() -> None:
    swift = (REPO / "HearthApp/Hearth/HearthSettingsView.swift").read_text(encoding="utf-8")
    assert "HearthEngine" not in swift
    assert "hearthEngine" not in swift
    assert "HearthNbCutoverStore" not in swift
    assert "hearthNbCutoverEnabled" not in swift
    assert "applyEngineSelection" not in swift
    assert "engineToggleAvailable" not in swift


def test_stop_and_launch_cleanup_boot_out_unselected_engine() -> None:
    swift = (REPO / "HearthApp/Hearth/DaemonManager.swift").read_text(encoding="utf-8")
    app = (REPO / "HearthApp/Hearth/AppState.swift").read_text(encoding="utf-8")
    stop = swift[
        swift.index("func stopEnginesThatDoNotMatchSelection") : swift.index("func unloadLaunchAgent() async throws")
    ]
    assert "legacyLaunchAgentLabel" in stop
    assert "nbLaunchAgentLabel" in stop
    assert "stopAndUnloadLaunchAgent" in stop
    unload = swift[
        swift.index("func unloadLaunchAgent() async throws") : swift.index("private func readLaunchAgentProgram")
    ]
    assert "engineOperations.perform" in unload
    assert "stopEnginesThatDoNotMatchSelection()" in unload
    assert "bootoutLaunchAgentIfLoaded" in unload
    init_body = app[app.index("init()") : app.index("func revealEnv")]
    assert "stopUnselectedEnginesAtLaunch" in init_body
    assert "XCTestConfigurationFilePath" in init_body


def test_packaged_nb_bootstraps_only_when_the_engine_setting_selects_it() -> None:
    swift = (REPO / "HearthApp/Hearth/DaemonManager.swift").read_text(encoding="utf-8")
    start = swift.index("func bootstrapEnvironment")
    body = swift[start : swift.index("func bootstrapNbEnvironment", start)]
    assert "hearth-daemon-bootstrap-bundled.sh" in body
    assert "cannot install the hearth-nb engine yet" not in body
    assert body.index("cutoverEnabled()") < body.index("bootstrapNbEnvironment")
    package = (REPO / "scripts/package-bundled-daemon.sh").read_text(encoding="utf-8")
    assert "hearth-nb-bootstrap-bundled.sh" in package


def test_legacy_daemon_stays_until_nb_health_check() -> None:
    swift = (REPO / "HearthApp/Hearth/DaemonManager.swift").read_text(encoding="utf-8")
    load = swift[
        swift.index("func loadLaunchAgent()") : swift.index("func stopEnginesThatDoNotMatchSelection")
    ]
    assert load.index("await requireNbHealthyBeforeReplacingLegacy") < load.index("bootstrapLaunchAgentWithRetry")
    stable_marker = "try await waitForStableProcess(label: engine.launchAgentLabel)"
    legacy_marker = "try await stopAndUnloadLaunchAgent(label: HearthEngineConfig.legacyLaunchAgentLabel)"
    assert stable_marker in load
    assert load.index(legacy_marker) < load.index(stable_marker)
    assert "restoreLegacyDaemon" in load
    restore = swift[
        swift.index("private func restoreLegacyDaemon") : swift.index("func restoreLegacyDaemonForTests")
    ]
    assert "await stopAndUnloadLaunchAgent(label: nbLabel)" in restore
    assert "launchctlJobRegistered(label: nbLabel)" in restore
    assert "still registered" in restore
    stop = swift[
        swift.index("func stopEnginesThatDoNotMatchSelection") : swift.index("func unloadLaunchAgent() async throws")
    ]
    assert stop.index("await requireNbHealthyBeforeReplacingLegacy") < stop.index("stopAndUnloadLaunchAgent")
    sync = (REPO / "scripts/hearth-sync-nb-launch-agent.sh").read_text(encoding="utf-8")
    main = sync[sync.index("export HEARTH_DATA_DIR=") :]
    assert main.index("run_nb_doctor") < main.index(
        'bootstrap_launch_agent_with_retry "${PLIST}"'
    )
    assert "hearth_nb_environment_for_nb_status" in sync
    assert main.index('bootstrap_launch_agent_with_retry "${PLIST}"') < main.index(
        'ensure_job_gone "${LEGACY_LABEL}"'
    )
    assert main.index('ensure_job_gone "${LEGACY_LABEL}"') < main.index(
        'wait_for_stable_live_pid "${LABEL}"'
    )
    assert "leaving ${LEGACY_LABEL} in place" in sync
    assert "restoring ${LEGACY_LABEL}" in sync
    assert 'DATA_DIR="${SUP}/data"' in sync
    assert 'DATA_DIR="${SUP}/data/nb"' not in sync


def test_nb_status_env_drops_dotenv_overrides() -> None:
    swift = (REPO / "HearthApp/Hearth/DaemonManager.swift").read_text(encoding="utf-8")
    start = swift.index("func environmentForNbStatus")
    body = swift[start : swift.index("func processEnvironmentWithEnvFile", start)]
    assert "dotenvKeyAllowedForNbDoctor" in swift
    assert "allowListedDotenv" in body
    assert "dotenvKeyLooksSecret" in swift
    assert "HEARTH_TELEGRAM_ALLOWED_CHAT_IDS" in swift
    for key in (
        "PATH",
        "HOME",
        "PYTHONPATH",
        "HEARTH_NB_TEST_DAEMON",
        "HEARTH_NB_MAIL_FIXTURE",
        "HEARTH_NB_RESEARCH_FIXTURE",
        "HEARTH_NB_PRODUCTION_TOKEN",
        "HEARTH_LAUNCH_AGENT_LABEL",
        "HEARTH_ALLOWED_TEST_BOT_IDS",
        "HTTPS_PROXY",
        "SSL_CERT_FILE",
        "BASH_ENV",
        "PYTHONSTARTUP",
        "DYLD_",
        "_hearth_",
        "hearth_nb_",
    ):
        assert key in body
    assert 'env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"' in body
    assert "getpwuid" in body
    assert "nbLaunchAgentLabel" in body
    status = swift[swift.index("func runStatus") : swift.index("func launchAgentSnapshot")]
    assert "environmentForNbStatus()" in status
    assert "loadIntoProcessEnvironment()" not in status.split("environmentForNbStatus()", 1)[0].split("kind == .nb")[1]
    doctor = swift[swift.index("func runDoctor") : swift.index("func runStatus")]
    assert "runStatus()" in doctor


def test_bundled_nb_bootstrap_imports_dotenv_in_a_subshell() -> None:
    bundled = (REPO / "scripts/hearth-nb-bootstrap-bundled.sh").read_text(encoding="utf-8")
    assert "hearth_nb_source_dotenv_for_cutover" in bundled
    assert bundled.index("(") < bundled.index("hearth_nb_source_dotenv_for_cutover")
    assert "source ${APP_SUPPORT}/.env" not in bundled


def test_install_dev_bootstraps_nb_when_engine_flags_select_it() -> None:
    install = (REPO / "scripts/install-dev.sh").read_text(encoding="utf-8")
    assert "bootstrap_nb_venv_if_selected" in install
    assert "select_python_for_nb_venv" in install
    assert "select_python_for_legacy_venv" in install
    assert install.index("bootstrap_nb_venv_if_selected") < install.index("sync_launch_agent_if_ready")


def test_nb_bootstrap_resolves_python3_by_absolute_path() -> None:
    script = (REPO / "scripts/hearth-nb-bootstrap.sh").read_text(encoding="utf-8")
    lib = (REPO / "scripts/lib/hearth-nb-cutover-env.sh").read_text(encoding="utf-8")
    assert "command -v python3" not in script
    assert "hearth_nb_resolve_guard_python" in script
    assert "hearth_nb_resolve_guard_python" in lib
    assert "hearth_nb_absolute_python3" in lib
    assert "/usr/bin/python3" in lib
    source_idx = script.index("hearth_nb_source_dotenv_for_cutover")
    assert script.index("GUARD_PYTHON") < source_idx


def test_reveal_env_selects_dotenv_in_finder_without_reading() -> None:
    swift = (REPO / "HearthApp/Hearth/AppState.swift").read_text(encoding="utf-8")
    start = swift.index("func revealEnv()")
    body = swift[start : start + 200]
    assert "activateFileViewerSelecting" in body
    assert "envFile" in body
    assert "contentsOf" not in body



def test_app_startup_refreshes_release_pin_after_move_or_upgrade() -> None:
    manager = (REPO / "HearthApp/Hearth/DaemonManager.swift").read_text()
    refresh = manager.split("func refreshNbReleasePinAtLaunch()", 1)[1].split("\n    }\n", 1)[0]
    # Compares the saved wrapper's host path and release with the running app.
    assert "exec \\(quote(nbHost.path)) \\(quote(pin.runtime.path))" in refresh
    assert "HEARTH_RELEASE_ID=\\(quote(pin.id))" in refresh
    assert "try await bootstrapNbEnvironment(repoRoot: bundled)" in refresh
    assert "nbLaunchAgentPlistData(engine: nb)" in refresh
    launch = manager.split("func stopUnselectedEnginesAtLaunch", 1)[1].split("\n    }\n", 1)[0]
    assert "refreshNbReleasePinAtLaunch()" in launch
