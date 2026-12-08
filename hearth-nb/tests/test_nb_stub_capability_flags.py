"""Stub-reminder eval rows force HEARTH_NB_REMINDERS_ENABLED off (moved from frozen runner)."""

from __future__ import annotations

import os

import pytest

from hearth_nb_dev.test_quality.stub_flags import (
    apply_nb_stub_capability_flags,
    restore_nb_stub_capability_flags,
)


def test_apply_forces_flag_off_for_stub_reminder_and_restores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HEARTH_NB_REMINDERS_ENABLED", raising=False)
    backup = apply_nb_stub_capability_flags({"capability": "reminder"}, "stub-reminder")
    assert os.environ.get("HEARTH_NB_REMINDERS_ENABLED") == "0"
    restore_nb_stub_capability_flags(backup)
    assert "HEARTH_NB_REMINDERS_ENABLED" not in os.environ


def test_apply_restores_previous_on_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    backup = apply_nb_stub_capability_flags({"capability": "reminder"}, "reminders-stub-remind-me-at-5")
    assert os.environ.get("HEARTH_NB_REMINDERS_ENABLED") == "0"
    restore_nb_stub_capability_flags(backup)
    assert os.environ.get("HEARTH_NB_REMINDERS_ENABLED") == "1"


def test_apply_is_noop_without_stub_or_reminder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    assert apply_nb_stub_capability_flags({"capability": "reminder"}, "add-reminder") == {}
    assert apply_nb_stub_capability_flags({"capability": "email"}, "stub-email-send") == {}
    assert apply_nb_stub_capability_flags({}, "stub-reminder") == {}
    assert os.environ.get("HEARTH_NB_REMINDERS_ENABLED") == "1"
