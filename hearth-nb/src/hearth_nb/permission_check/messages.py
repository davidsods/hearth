"""Shared denial copy, fix steps, and redacted process context (HEA-255)."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Literal

from hearth_nb.permission_check.flags import nb_permission_check_enabled
from hearth_nb.permission_check.responsible import display_path, responsible_binary

PermissionKind = Literal[
    "calendars", "reminders", "contacts", "automation_mail", "automation_notes", "full_disk_access",
]
PermissionState = Literal[
    "granted", "denied", "not_determined", "unavailable", "unknown",
    "app_not_running", "support_not_installed",
]
ProcessKind = Literal["launchd agent", "terminal", "app"]
_ALL_KINDS: tuple[PermissionKind, ...] = (
    "calendars", "reminders", "contacts", "automation_mail", "automation_notes", "full_disk_access",
)
_DISPLAY = {
    "calendars": "Calendars", "reminders": "Reminders", "contacts": "Contacts",
    "automation_mail": "Automation (Mail)", "automation_notes": "Automation (Notes)",
    "full_disk_access": "Full Disk Access",
}
_SETTINGS = {
    "calendars": "System Settings → Privacy & Security → Calendars",
    "reminders": "System Settings → Privacy & Security → Reminders",
    "contacts": "System Settings → Privacy & Security → Contacts",
    "automation_mail": "System Settings → Privacy & Security → Automation",
    "automation_notes": "System Settings → Privacy & Security → Automation",
    "full_disk_access": "System Settings → Privacy & Security → Full Disk Access",
}
# Optional extras in hearth-nb/pyproject.toml that provide a probe's framework.
_INSTALL_HINT = {"contacts": "pip install 'hearth-nb[contacts]'"}


@dataclass(frozen=True, slots=True)
class ProcessIdentity:
    executable_basename: str
    bundle_identifier: str | None
    process_kind: ProcessKind
    responsible_binary: str | None = None


def _bundle_identifier() -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        from Foundation import NSBundle  # type: ignore[import-not-found]

        ident = NSBundle.mainBundle().bundleIdentifier()
        return str(ident).strip() if ident else None
    except Exception:
        return None


def _process_kind(bundle: str | None) -> ProcessKind:
    if (os.environ.get("LAUNCH_JOB_LABEL") or "").strip():
        return "launchd agent"
    xpc = (os.environ.get("XPC_SERVICE_NAME") or "").strip().lower()
    if xpc and ("hearth" in xpc or xpc.endswith(".xpc")):
        return "launchd agent"
    if bundle:
        return "app"
    return "terminal"


def current_process_identity() -> ProcessIdentity:
    base = os.path.basename(os.path.realpath(sys.executable)) or "python"
    bundle = _bundle_identifier()
    try:
        responsible: str | None = display_path(responsible_binary())
    except Exception:
        responsible = None
    return ProcessIdentity(base, bundle, _process_kind(bundle), responsible)


def process_label(identity: ProcessIdentity | None = None) -> str:
    ident = identity or current_process_identity()
    return ident.responsible_binary or ident.bundle_identifier or ident.executable_basename or "this process"


def process_context_lines(identity: ProcessIdentity) -> list[str]:
    lines = ["Process asking for access:", f"  process kind: {identity.process_kind}"]
    if identity.bundle_identifier:
        lines.insert(1, f"  bundle id: {identity.bundle_identifier}")
    if identity.responsible_binary:
        lines.append(f"  responsible binary (grant this): {identity.responsible_binary}")
    return lines


def process_context_for_doctor(identity: ProcessIdentity) -> dict[str, str | None]:
    return {
        "executable": identity.executable_basename,
        "bundle_id": identity.bundle_identifier,
        "process_kind": identity.process_kind,
        "responsible_binary": identity.responsible_binary,
    }


def _app_name(kind: PermissionKind) -> str:
    return "Mail" if kind == "automation_mail" else "Notes"


def fix_step(kind: PermissionKind, *, label: str | None = None, state: PermissionState | None = None) -> str:
    if state == "app_not_running" and kind.startswith("automation_"):
        return f"App not running — open {_app_name(kind)} yourself and re-check (Hearth never launches it)."
    if state == "support_not_installed" and kind in _INSTALL_HINT:
        return (
            f"{_DISPLAY[kind]} support isn't installed in the hearth-nb venv. "
            f"Run {_INSTALL_HINT[kind]} in that venv, restart hearth-nb, then re-check."
        )
    who = label or process_label()
    pane = _SETTINGS[kind]
    if kind.startswith("automation_"):
        return f"Open {pane}, find {who} and enable {_app_name(kind)}, then try again."
    return f"Add {who} in {pane} and turn it on, then try again."


def denied_user_message(kind: PermissionKind, *, label: str | None = None) -> str:
    who = label or process_label()
    if kind == "full_disk_access":
        return f"{_DISPLAY[kind]} isn't granted for {who}. {fix_step(kind, label=who)}"
    if kind.startswith("automation_"):
        app = _app_name(kind)
        return f"{app} automation isn't allowed for {who} yet. {fix_step(kind, label=who)}"
    return f"{_DISPLAY[kind]} access isn't granted for {who} yet. {fix_step(kind, label=who)}"


def tool_denied_message(kind: PermissionKind, *, legacy: str) -> str:
    return denied_user_message(kind) if nb_permission_check_enabled() else legacy


def permission_line(kind: PermissionKind, state: PermissionState) -> str:
    return f"{_DISPLAY[kind]}: {state.replace('_', ' ')}"