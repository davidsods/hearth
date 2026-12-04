"""Tests for mac-verify-preflight classifiers (mocked Mac inputs)."""

from __future__ import annotations

from hearth_daemon.mac_verify_env import (
    check_battery_low,
    check_locked_preflight,
    check_tg_probe,
)


def test_battery_low_on_unplugged() -> None:
    sample = "Now drawing from 'Battery Power'  -InternalBattery-0 (id=123)	24%; discharging; 0:42 remaining"
    fail = check_battery_low(sample, threshold_percent=30)
    assert fail is not None
    assert fail.exit_code == 13
    assert "24%" in fail.reason


def test_battery_ok_on_ac() -> None:
    sample = "Now drawing from 'AC Power'  -InternalBattery-0 (id=123)	99%; charging;"
    assert check_battery_low(sample, threshold_percent=30) is None


def test_locked_from_exit_code() -> None:
    fail = check_locked_preflight(10, "frontmost_bundle=com.apple.loginwindow")
    assert fail is not None
    assert fail.exit_code == 10
    assert "locked" in fail.reason.lower()


def test_tg_probe_not_hearth_chat() -> None:
    out = "\n".join(
        [
            "VERDICT=NOT_HEARTH_CHAT",
            "hearth_in_header=false",
            "ax_trusted=true",
        ]
    )
    fail = check_tg_probe(out, exit_code=4)
    assert fail is not None
    assert fail.exit_code == 14
    assert "bot chat" in fail.reason.lower()


def test_tg_probe_ok() -> None:
    out = "VERDICT=OK\nhearth_in_header=true\nax_trusted=true"
    assert check_tg_probe(out, exit_code=0) is None


def test_tg_probe_offscreen_window_message() -> None:
    out = "cg_window id=42 onscreen=false rect=...\nERR capture-all-black-offscreen"
    fail = check_tg_probe(out, exit_code=12)
    assert fail is not None
    assert fail.exit_code == 15
    assert "off-screen" in fail.reason.lower()


def test_tg_probe_capture_no_image_screen_recording() -> None:
    out = "ERR capture-no-image (grant Screen Recording for Terminal or tg-drive)"
    fail = check_tg_probe(out, exit_code=13)
    assert fail is not None
    assert "screen recording" in fail.reason.lower()


def test_tg_probe_all_black_not_screen_recording_msg() -> None:
    out = "cg_window id=42 onscreen=true rect=...\nERR capture-all-black-offscreen"
    fail = check_tg_probe(out, exit_code=12)
    assert fail is not None
    assert "off-screen" in fail.reason.lower()
    assert "screen recording" not in fail.reason.lower()


def test_tg_probe_window_not_onscreen_exit() -> None:
    out = "ERR window-not-onscreen"
    fail = check_tg_probe(out, exit_code=21)
    assert fail is not None
    assert fail.exit_code == 15
    assert "dock" in fail.reason.lower()