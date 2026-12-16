"""Hearth.app hearth-nb LaunchAgent assets (HEA-159)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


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


def test_app_doctor_checks_venv_nb_before_legacy_doctor() -> None:
    swift = (REPO / "HearthApp/Hearth/DaemonManager.swift").read_text(encoding="utf-8")
    start = swift.index("func runDoctor()")
    body = swift[start : swift.index("func runStatus()", start)]
    assert '"-m", "hearth_nb", "doctor"' in body
    assert '"-m", "hearth_daemon", "--doctor"' in body
    assert body.index("hearth_nb") < body.index("hearth_daemon")


def test_settings_view_has_no_engine_toggle() -> None:
    swift = (REPO / "HearthApp/Hearth/HearthSettingsView.swift").read_text(encoding="utf-8")
    assert "Toggle(" not in swift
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
