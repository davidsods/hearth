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