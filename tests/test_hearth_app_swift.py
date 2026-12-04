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
    token_store = ROOT / "HearthApp/Hearth/TelegramTokenStore.swift"
    assert "secrets/telegram-bot-token" in token_store.read_text(encoding="utf-8")


def test_info_plist_marketing_and_build_versions():
    plist = (ROOT / "HearthApp/Hearth/Info.plist").read_text(encoding="utf-8")
    assert "<string>0.7.10</string>" in plist
    assert re.search(r"<key>CFBundleVersion</key>\s*<string>6</string>", plist)


def test_onboarding_window_dismisses_when_complete():
    coordinator = (ROOT / "HearthApp/Hearth/LaunchWindowCoordinator.swift").read_text(
        encoding="utf-8"
    )
    assert "dismissWindow" in coordinator
    assert "onChange(of: appState.showOnboarding)" in coordinator
    # Setup wizard must present Welcome even when onboarding was already completed (HEA-37).
    assert "guard appState.showOnboarding else { return }" not in coordinator

    app_state = (ROOT / "HearthApp/Hearth/AppState.swift").read_text(encoding="utf-8")
    assert "closeOnboardingWindowsIfPresent" in app_state
    assert "func openSetupWizard()" in app_state
    assert re.search(
        r"showOnboarding\s*=\s*false",
        app_state,
    )
    complete = re.search(
        r"func completeOnboarding\(\)[^{]*\{([^}]*(?:\{[^}]*\}[^}]*)*)\}",
        app_state,
        re.DOTALL,
    )
    assert complete
    assert "OnboardingStore.completedKey" in complete.group(1)


def test_app_state_uses_hearth_status_not_stale_doctor_string():
    app_state = APP_STATE.read_text(encoding="utf-8")
    assert "hearthStatus" in app_state
    assert "runStatus" in app_state
    assert "All checks passed" not in app_state


def test_status_bar_controller_observes_hearth_status():
    bar = (ROOT / "HearthApp/Hearth/StatusBarController.swift").read_text(encoding="utf-8")
    assert "$hearthStatus" in bar
    assert "$daemonRunning" not in bar


def test_onboarding_finish_uses_working_state():
    onboarding = (ROOT / "HearthApp/Hearth/OnboardingView.swift").read_text(encoding="utf-8")
    assert "hearthStatus.state == .working" in onboarding
    assert "doctorSummary" not in onboarding


def test_telegram_onboarding_step_guided_botfather():
    step = (ROOT / "HearthApp/Hearth/TelegramOnboardingStepView.swift").read_text(encoding="utf-8")
    assert "TelegramOnboardingStepView" in step
    assert "Open BotFather in Telegram" in step
    assert "Paste from clipboard" in step
    assert "Verify token" in step
    assert "/start" in step
    link = (ROOT / "HearthApp/Hearth/TelegramBotFatherLink.swift").read_text(encoding="utf-8")
    assert "tg://resolve?domain=BotFather" in link
    assert "https://t.me/BotFather" in link
    assert "TelegramOnboardingStepView" in (ROOT / "HearthApp/Hearth/OnboardingView.swift").read_text(
        encoding="utf-8"
    )
    token_store = (ROOT / "HearthApp/Hearth/TelegramTokenStore.swift").read_text(encoding="utf-8")
    assert "func saveToken" in token_store
    assert "TelegramTokenKeychain" in token_store


def test_status_menu_view_shows_plain_state_labels():
    menu = (ROOT / "HearthApp/Hearth/StatusMenuView.swift").read_text(encoding="utf-8")
    assert "hearthStatus.titleLine" in menu
    assert "hearthStatus.summary" in menu
    assert "Daemon running" not in menu


def test_onboarding_wires_mac_preflight_section():
    onboarding = (ROOT / "HearthApp/Hearth/OnboardingView.swift").read_text(encoding="utf-8")
    assert "macPreflightSection" in onboarding
    assert "MacPreflightService" in onboarding
    assert "onboarding.mac.preflight" in onboarding
    install = (ROOT / "scripts/install-dev.sh").read_text(encoding="utf-8")
    assert "run_mac_preflight" in install
    assert "hearth_daemon.mac_preflight" in install


def test_present_onboarding_skips_when_already_complete():
    delegate = (ROOT / "HearthApp/Hearth/HearthAppDelegate.swift").read_text(encoding="utf-8")
    assert "presentOnboarding()" in delegate
    assert "OnboardingStore.completedKey" in delegate.split("presentOnboarding")[1][:400]


def test_status_menu_model_covers_every_action():
    model = (ROOT / "HearthApp/Hearth/StatusMenuModel.swift").read_text(encoding="utf-8")
    menu_view = (ROOT / "HearthApp/Hearth/StatusMenuView.swift").read_text(encoding="utf-8")
    assert "enum StatusMenuCommand" in model
    for command in (
        "startDaemon",
        "stopDaemon",
        "runHealthCheck",
        "openLogsFolder",
        "openSettingsEnv",
        "openSetupWizard",
        "uninstallKeepData",
        "removeEverything",
        "quit",
    ):
        assert command in model
    assert "opensOnboardingWindow" in model
    assert "StatusMenuModel.menuItems" in menu_view
    assert "openSetupWizard" in model
    uninstall = (ROOT / "HearthApp/Hearth/HearthUninstallService.swift").read_text(encoding="utf-8")
    assert "uninstall-dev.sh" in uninstall
    assert "uninstallScriptURL" in uninstall
    assert "never log" in uninstall.lower()
    assert "showOnboarding = true" in (ROOT / "HearthApp/Hearth/AppState.swift").read_text(
        encoding="utf-8"
    )


def test_setup_wizard_menu_uses_open_setup_wizard_not_raw_notification():
    menu = (ROOT / "HearthApp/Hearth/StatusMenuView.swift").read_text(encoding="utf-8")
    assert "NotificationCenter.default.post(name: .hearthOpenOnboarding" not in menu
    assert "StatusMenuModel.perform" in menu


def test_primary_fix_setup_wizard_calls_open_setup_wizard():
    app_state = APP_STATE.read_text(encoding="utf-8")
    fix_block = app_state.split("func applyPrimaryFix()")[1].split("func bootstrapAndStart")[0]
    assert 'case "setup_wizard"' in fix_block
    assert "openSetupWizard()" in fix_block
    assert "NotificationCenter.default.post(name: .hearthOpenOnboarding" not in fix_block