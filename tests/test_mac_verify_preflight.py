"""Tests for macOS verify preflight notice classification."""

from __future__ import annotations

from hearth_daemon.mac_verify_preflight import (
    BACKGROUND_ITEMS_WARN,
    classify_notification_ocr,
    is_background_items_informational,
    is_permission_prompt,
)


def test_background_items_sample_from_mac_verify() -> None:
    ocr = [
        "Background Items Added",
        '"python" can run in the background. You can manage background activity in Login Items & Extensions.',
    ]
    assert classify_notification_ocr(ocr) == "background_items_informational"
    assert is_permission_prompt("\n".join(ocr)) is False


def test_macos_26_app_background_activity_ocr_sample() -> None:
    """Real Notification Center OCR from macOS 26 (owner=Notification Center, layer=21)."""
    ocr = [
        "App Background Activity",
        '"python" can run in the background. You can',
        "manage background activity in Login Items &",
        "Extensions.",
    ]
    combined = "\n".join(ocr)
    assert is_background_items_informational(combined)
    assert classify_notification_ocr(ocr) == "background_items_informational"
    assert is_permission_prompt(combined) is False


def test_accessibility_prompt_is_permission() -> None:
    ocr = [
        '"Hearth" would like to control this computer using accessibility features.',
        "Don't Allow",
        "Allow",
    ]
    assert classify_notification_ocr(ocr) == "permission_prompt"


def test_automation_prompt_is_permission() -> None:
    ocr = [
        'Hearth would like to control Telegram using automation.',
        "OK",
        "Don't Allow",
    ]
    assert classify_notification_ocr(ocr) == "permission_prompt"


def test_unknown_notification_stays_unknown() -> None:
    assert classify_notification_ocr(["Something unexpected happened"]) == "unknown"


def test_empty_ocr_unknown() -> None:
    assert classify_notification_ocr([]) == "unknown"


def test_warn_message_constant() -> None:
    assert "Background Items" in BACKGROUND_ITEMS_WARN
    assert "WARN:" in BACKGROUND_ITEMS_WARN


def test_hearth_preflight_display_asleep_uses_int_compare() -> None:
    from pathlib import Path

    swift = (Path(__file__).resolve().parents[1] / "scripts/tg/hearth-preflight.swift").read_text(
        encoding="utf-8"
    )
    assert "CGDisplayIsAsleep(CGMainDisplayID()) != 0" in swift


def test_hearth_preflight_swift_uses_classifier_concepts() -> None:
    from pathlib import Path

    swift = (Path(__file__).resolve().parents[1] / "scripts/tg/hearth-preflight.swift").read_text(
        encoding="utf-8"
    )
    assert BACKGROUND_ITEMS_WARN in swift
    assert "isBackgroundItemsInformational" in swift


def test_mac_verify_tg_build_and_caffeinate_scope() -> None:
    from pathlib import Path

    verify = (Path(__file__).resolve().parents[1] / "scripts/hearth-mac-verify.sh").read_text(
        encoding="utf-8"
    )
    assert "preflight tg-tool build failed" in verify
    assert "exit 16" in verify or "fail 16" in verify
    assert "pid ${pid}(caffeinate)" in verify or "pid ${CAFF_PID}(caffeinate)" in verify
    assert "hearth-sync-launch-agent.sh" in verify
    assert "hearth-daemon-launch" in verify


def test_mac_verify_uses_preflight_script() -> None:
    from pathlib import Path

    verify = (Path(__file__).resolve().parents[1] / "scripts/hearth-mac-verify.sh").read_text(
        encoding="utf-8"
    )
    assert "mac-verify-preflight.sh" in verify
    preflight = (Path(__file__).resolve().parents[1] / "scripts/mac-verify-preflight.sh").read_text(
        encoding="utf-8"
    )
    assert "Background Items notice visible" in preflight
    assert "verify continues" in preflight


def test_launch_agent_plist_associates_hearth_app() -> None:
    from pathlib import Path

    swift = (Path(__file__).resolve().parents[1] / "HearthApp/Hearth/DaemonManager.swift").read_text(
        encoding="utf-8"
    )
    assert "AssociatedBundleIdentifiers" in swift
    assert "com.hearth.app" in swift
    assert "daemonLaunchWrapper" in swift
    assert "launchctlJobRegistered" in swift
    assert "bootstrap" in swift
    assert "bootout" in swift
    assert "waitForLaunchAgentGone" in swift
    assert "bootstrapLaunchAgentWithRetry" in swift
    paths = (Path(__file__).resolve().parents[1] / "HearthApp/Hearth/HearthPaths.swift").read_text(
        encoding="utf-8"
    )
    assert "hearth-daemon-launch" in paths