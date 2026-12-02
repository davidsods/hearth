"""install-state.json contract (install-dev.sh → Hearth.app)."""

from __future__ import annotations

import json

from hearth_daemon.install_state import (
    INSTALL_STATE_VERSION,
    InstallState,
    repo_layout_valid,
    telegram_masked_suffix,
)


def test_install_state_roundtrip():
    payload = {
        "state_version": INSTALL_STATE_VERSION,
        "repo_path": "/Users/david/hearth",
        "ollama_model": "llama3.2",
        "token_present": True,
        "daemon_launchagent_installed": False,
        "dev_test_install": True,
        "channels": "telegram-only",
    }
    state = InstallState.from_dict(payload)
    assert not state.validate()
    assert state.token_present is True


def test_telegram_masked_suffix_never_full_token():
    assert "1234567890" not in telegram_masked_suffix("1234567890:ABCDEFghijklmnopqrstuvwxyz")
    masked = telegram_masked_suffix("1234567890:ABCDEFghijklmnopqrstuvwxyz")
    assert masked.endswith("wxyz)")
    assert ":" not in masked


def test_install_scripts_reference_install_state():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    install = (root / "scripts/install-dev.sh").read_text(encoding="utf-8")
    receipt = (root / "scripts/lib/install-receipt.sh").read_text(encoding="utf-8")
    assert "hearth_write_install_state" in install
    assert "install-state.json" in receipt
    store = (root / "HearthApp/Hearth/OnboardingStore.swift").read_text(encoding="utf-8")
    assert "applyInstallState" in store
    assert "preservedTelegramToken" not in store


def test_repo_layout_helper(tmp_path):
    assert not repo_layout_valid(tmp_path)
    (tmp_path / "src" / "hearth_daemon").mkdir(parents=True)
    assert repo_layout_valid(tmp_path)