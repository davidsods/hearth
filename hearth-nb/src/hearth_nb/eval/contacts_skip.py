"""Eval skip rules for requires_contacts metadata (HEA-92)."""

from __future__ import annotations

import sys
from typing import Any


def contacts_eval_should_skip(metadata: dict[str, Any]) -> tuple[bool, str]:
    if not metadata.get("requires_contacts"):
        return False, ""
    if metadata.get("contacts_eval_fixture"):
        return False, ""
    from hearth_nb.contacts.runtime import nb_contacts_enabled

    if not nb_contacts_enabled():
        return True, "requires_contacts skipped (HEARTH_NB_CONTACTS_ENABLED is off)"
    if sys.platform != "darwin":
        return True, "requires_contacts skipped (macOS only)"
    try:
        import Contacts  # noqa: F401
    except ImportError:
        return True, "requires_contacts skipped (pyobjc-framework-Contacts missing)"
    return False, ""