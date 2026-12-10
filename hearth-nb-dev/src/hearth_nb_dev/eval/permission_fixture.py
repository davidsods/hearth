"""Hermetic TCC states for HEA-255 eval cases."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from hearth_nb.permission_check.messages import PermissionKind
from hearth_nb.permission_check.messages import PermissionState
from hearth_nb.permission_check.probe import (
    FakePermissionProbeBackend,
    reset_permission_probe_backend_for_tests,
    set_permission_probe_backend_for_tests,
)

_VALID: frozenset[PermissionState] = frozenset(
    {"granted", "denied", "not_determined", "unavailable", "app_not_running", "support_not_installed", "unknown"}
)


def _parse_states(meta: Mapping[str, Any]) -> dict[PermissionKind, PermissionState]:
    raw = meta.get("permission_eval_states")
    if not isinstance(raw, dict):
        return {}
    out: dict[PermissionKind, PermissionState] = {}
    for key, value in raw.items():
        state = str(value).strip()
        if state in _VALID and key in {
            "calendars",
            "reminders",
            "contacts",
            "automation_mail",
            "automation_notes",
            "full_disk_access",
        }:
            out[key] = state  # type: ignore[assignment]
    return out


def apply_permission_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta:
        return False
    if not meta.get("permission_eval_fixture") and not meta.get("permission_eval_states"):
        return False
    states = _parse_states(meta)
    set_permission_probe_backend_for_tests(FakePermissionProbeBackend(states))
    return True


def clear_permission_eval_fixture() -> None:
    reset_permission_probe_backend_for_tests()