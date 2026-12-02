"""Static guards for Hearth.app Swift sources (no macOS runtime)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_STATE = ROOT / "HearthApp/Hearth/AppState.swift"


def _app_state_init_body() -> str:
    text = APP_STATE.read_text(encoding="utf-8")
    match = re.search(r"init\(\)\s*\{", text)
    assert match, "AppState.init() not found"
    start = match.end()
    depth = 1
    i = start
    while i < len(text) and depth:
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        i += 1
    return text[start : i - 1]


def test_app_state_init_must_not_touch_nsapp():
    body = _app_state_init_body()
    assert "NSApp" not in body
    assert "NSApplication" not in body
    assert "applyActivationPolicy" not in body


def test_hearth_app_delegate_apply_activation_policy_is_nil_safe():
    delegate = (ROOT / "HearthApp/Hearth/HearthAppDelegate.swift").read_text(encoding="utf-8")
    assert "guard let app = NSApp" in delegate


def test_install_scripts_purge_legacy_telegram_defaults_key():
    install = (ROOT / "scripts/install-dev.sh").read_text(encoding="utf-8")
    uninstall = (ROOT / "scripts/uninstall-dev.sh").read_text(encoding="utf-8")
    assert 'defaults delete "${APP_BUNDLE_ID}" hearth.preservedTelegramToken' in install
    assert "hearth.preservedTelegramToken" in uninstall
    assert not re.search(r"defaults write[^\n]*preservedTelegramToken", install)


def test_info_plist_marketing_and_build_versions():
    plist = (ROOT / "HearthApp/Hearth/Info.plist").read_text(encoding="utf-8")
    assert "<string>0.7.7</string>" in plist
    assert re.search(r"<key>CFBundleVersion</key>\s*<string>4</string>", plist)