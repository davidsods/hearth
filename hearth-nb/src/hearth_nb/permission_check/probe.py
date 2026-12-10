"""Read-only TCC probe (PyObjC EventKit/Contacts MIT; ctypes AppleEvents, askUserIfNeeded=false)."""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from hearth_nb.permission_check.messages import (
    PermissionKind,
    PermissionState,
    ProcessIdentity,
    _ALL_KINDS,
    current_process_identity,
    fix_step,
    permission_line,
    process_context_lines,
    process_label,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PermissionEntry:
    kind: PermissionKind
    state: PermissionState
    fix: str | None


@dataclass(frozen=True, slots=True)
class PermissionReport:
    process: ProcessIdentity
    entries: tuple[PermissionEntry, ...]


class PermissionProbeBackend(Protocol):
    def probe(self) -> dict[PermissionKind, PermissionState]: ...


def _ek_map(status: int) -> PermissionState:
    if status in {3, 4}:
        return "granted"
    if status == 0:
        return "not_determined"
    return "denied" if status in {1, 2} else "unavailable"


def _ek_entity(entity_type: int) -> PermissionState:
    if sys.platform != "darwin":
        return "unavailable"
    try:
        import EventKit  # type: ignore[import-not-found]
    except ImportError:
        return "unavailable"
    try:
        return _ek_map(int(EventKit.EKEventStore.authorizationStatusForEntityType_(entity_type)))
    except Exception:
        logger.exception("EventKit status read failed")
        return "unavailable"


def _contacts_status() -> PermissionState:
    if sys.platform != "darwin":
        return "unavailable"
    try:
        import Contacts  # type: ignore[import-not-found]
    except ImportError:
        return "support_not_installed"
    try:
        return _ek_map(int(Contacts.CNContactStore.authorizationStatusForEntityType_(Contacts.CNEntityTypeContacts)))
    except Exception:
        return "unavailable"


_TYPE_APPLICATION_BUNDLE_ID = 0x62756E64  # 'bund' (typeApplicationBundleID)
_ASK_USER_IF_NEEDED = 0  # never prompt from a read-only check


class _AEDesc(ctypes.Structure):
    _fields_ = [("descriptorType", ctypes.c_uint32), ("dataHandle", ctypes.c_void_p)]


def _configure_ae_lib(lib: ctypes.CDLL) -> tuple[ctypes._CFuncPtr, ctypes._CFuncPtr, ctypes._CFuncPtr]:
    create = lib.AECreateDesc
    create.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(_AEDesc)]
    create.restype = ctypes.c_int32
    dispose = lib.AEDisposeDesc
    dispose.argtypes = [ctypes.POINTER(_AEDesc)]
    dispose.restype = ctypes.c_int32
    determine = lib.AEDeterminePermissionToAutomateTarget
    determine.argtypes = [
        ctypes.POINTER(_AEDesc),
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint8,
    ]
    determine.restype = ctypes.c_int32
    return create, dispose, determine


def automation_status_from_osstatus(err: int) -> PermissionState:
    """Map AEDeterminePermissionToAutomateTarget OSStatus (return value only)."""
    if err == 0:
        return "granted"
    if err == -1743:
        return "denied"
    if err == -1744:
        return "not_determined"
    if err == -600:  # procNotFound: target app isn't running; we never launch it.
        return "app_not_running"
    return "unknown"


def _automation_direct(bundle_id: str) -> PermissionState:
    if sys.platform != "darwin":
        return "unavailable"
    try:
        path = ctypes.util.find_library("ApplicationServices")
        if not path:
            return "unknown"
        lib = ctypes.CDLL(path)
        create, dispose, determine = _configure_ae_lib(lib)
    except (OSError, AttributeError, ctypes.ArgumentError):
        return "unknown"
    desc = _AEDesc()
    encoded = bundle_id.encode("utf-8")
    buf = ctypes.create_string_buffer(encoded)
    try:
        buf_ptr = ctypes.cast(buf, ctypes.c_void_p)
        if int(create(_TYPE_APPLICATION_BUNDLE_ID, buf_ptr, len(encoded), ctypes.byref(desc))) != 0:
            return "unknown"
        err = int(determine(ctypes.byref(desc), 0x2A2A2A2A, 0x2A2A2A2A, _ASK_USER_IF_NEEDED))
    except (OSError, ctypes.ArgumentError, ValueError):
        return "unknown"
    finally:
        try:
            dispose(ctypes.byref(desc))
        except (OSError, ctypes.ArgumentError):
            pass
    return automation_status_from_osstatus(err)



_AUTOMATION_TIMEOUT_S = 3.0
_AUTOMATION_CHILD = (
    "import sys\n"
    "from hearth_nb.permission_check.probe import _automation_direct\n"
    "sys.stdout.write(_automation_direct(sys.argv[1]))\n"
)
_AUTOMATION_STATES = frozenset(
    {"granted", "denied", "not_determined", "unavailable", "unknown", "app_not_running"}
)


def _automation(bundle_id: str) -> PermissionState:
    """Automation permission for bundle_id; read-only and bounded in time.

    Live on the Mac, AEDeterminePermissionToAutomateTarget with a 'bund' target can block
    indefinitely for Notes (it waits on consent UI and never returns). Run the call in a
    child process and give up after a few seconds, reporting "unknown" instead of hanging
    doctor. askUserIfNeeded stays 0 in the child.
    """
    if sys.platform != "darwin":
        return "unavailable"
    import subprocess

    try:
        proc = subprocess.run(
            [sys.executable, "-c", _AUTOMATION_CHILD, bundle_id],
            capture_output=True,
            text=True,
            timeout=_AUTOMATION_TIMEOUT_S,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return "unknown"
    state = proc.stdout.strip()
    return state if state in _AUTOMATION_STATES else "unknown"  # type: ignore[return-value]


def _full_disk() -> PermissionState:
    if sys.platform != "darwin":
        return "unavailable"
    mail = Path.home() / "Library" / "Mail"
    if not mail.exists():
        return "not_determined"
    try:
        with os.scandir(mail):
            return "granted"
    except PermissionError:
        return "denied"
    except OSError:
        return "unavailable"


class DarwinPermissionProbeBackend:
    def probe(self) -> dict[PermissionKind, PermissionState]:
        return {
            "calendars": _ek_entity(0), "reminders": _ek_entity(1), "contacts": _contacts_status(),
            "automation_mail": _automation("com.apple.mail"), "automation_notes": _automation("com.apple.Notes"),
            "full_disk_access": _full_disk(),
        }


class FakePermissionProbeBackend:
    def __init__(self, states: dict[PermissionKind, PermissionState] | None = None) -> None:
        self._states = dict(states or {})

    def probe(self) -> dict[PermissionKind, PermissionState]:
        return {k: self._states.get(k, "unavailable") for k in _ALL_KINDS}


_TEST_BACKEND: PermissionProbeBackend | None = None


def set_permission_probe_backend_for_tests(backend: PermissionProbeBackend | None) -> None:
    global _TEST_BACKEND
    _TEST_BACKEND = backend


def reset_permission_probe_backend_for_tests() -> None:
    set_permission_probe_backend_for_tests(None)


def probe_permissions(*, identity: ProcessIdentity | None = None) -> PermissionReport:
    process = identity or current_process_identity()
    label = process_label(process)
    raw = (_TEST_BACKEND or DarwinPermissionProbeBackend()).probe()
    states = {k: raw.get(k, "unavailable") for k in _ALL_KINDS}
    entries = tuple(
        PermissionEntry(k, s, None if s == "granted" else fix_step(k, label=label, state=s))
        for k, s in states.items()
    )
    return PermissionReport(process, entries)


def format_permission_report(report: PermissionReport) -> str:
    lines = ["Mac permissions (read-only check):", *process_context_lines(report.process), ""]
    for entry in report.entries:
        lines.append(permission_line(entry.kind, entry.state))
        if entry.fix:
            lines.append(f"  Fix: {entry.fix}")
    return "\n".join(lines)