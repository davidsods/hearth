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


def test_bootstrap_script_sources_app_support_env_then_unsets_cutover() -> None:
    script = (REPO / "scripts/hearth-nb-bootstrap.sh").read_text(encoding="utf-8")
    assert 'source "${APP_SUPPORT}/.env"' in script
    assert "unset HEARTH_NB_CUTOVER" in script
    unset_idx = script.index("unset HEARTH_NB_CUTOVER")
    guard_idx = script.index("hearth_nb cutover bootstrap-guard")
    assert unset_idx < guard_idx


def test_nb_launch_wrapper_unsets_cutover_after_sourcing_env() -> None:
    swift = (REPO / "HearthApp/Hearth/DaemonManager.swift").read_text(encoding="utf-8")
    start = swift.index("ensureNbLaunchWrapper")
    section = swift[start : start + 1200]
    assert 'source "${SUP}/.env"' in section
    assert "unset HEARTH_NB_CUTOVER" in section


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