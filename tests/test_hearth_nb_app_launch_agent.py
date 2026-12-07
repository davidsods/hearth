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
    assert "hearth_nb cutover bootstrap-guard" in script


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
    guard_idx = script.index("hearth_nb cutover bootstrap-guard")
    assert source_idx < guard_idx
    # The interpreter used for the guard is chosen before .env can change PATH.
    assert script.index("GUARD_PYTHON") < source_idx


def test_nb_launch_wrapper_unsets_cutover_after_sourcing_env() -> None:
    section = _nb_launch_wrapper_source()
    assert 'source "$1"' in section
    assert '"${SUP}/.env"' in section
    assert "unset HEARTH_NB_CUTOVER" in section
    assert "unset HEARTH_NB_TEST_DAEMON" in section
    assert "/bin/bash" in section
    assert "/usr/bin/env" in section
    assert section.index('source "$1"') < section.index("unset HEARTH_NB_CUTOVER")
    assert section.index("unset HEARTH_NB_CUTOVER") < section.index("/usr/bin/env")
    assert section.index("/usr/bin/env") < section.index('exec "${SUP}/venv-nb/bin/python"')
    assert 'export HEARTH_DATA_DIR="${HOME}/Library/Application Support/Hearth/data/nb"' in section
    assert 'mkdir -p "${SUP}/data/nb"' in section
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
    load_end = swift.index("func unloadLaunchAgent()", load_start)
    load = swift[load_start:load_end]
    rollback_at = load.index("rollbackToLegacyEngine")
    exclusive_at = load.index("enforceExclusiveEngine")
    bootstrap_at = load.index("bootstrapLaunchAgentWithRetry")
    verify_at = load.rindex("verifyOnlyOneEngineLoaded")
    assert rollback_at < bootstrap_at
    assert exclusive_at < bootstrap_at
    assert verify_at > bootstrap_at
    assert "verifyOnlyOneEngineLoaded" in load[:bootstrap_at]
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


def test_app_launch_applies_engine_selection() -> None:
    swift = (REPO / "HearthApp/Hearth/AppState.swift").read_text(encoding="utf-8")
    assert "applyFactoryDefaultsIfNeeded()" in swift
    assert "applyEngineSelection(HearthEngineStore.effectiveKind())" in swift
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


def test_reveal_env_selects_dotenv_in_finder_without_reading() -> None:
    swift = (REPO / "HearthApp/Hearth/AppState.swift").read_text(encoding="utf-8")
    start = swift.index("func revealEnv()")
    body = swift[start : start + 200]
    assert "activateFileViewerSelecting" in body
    assert "envFile" in body
    assert "contentsOf" not in body