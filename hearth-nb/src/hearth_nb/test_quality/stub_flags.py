"""Flag-aware stub/unavailable expectations in one place (HEA-185)."""

from __future__ import annotations

import os
from typing import Any, Mapping

# Env var when set and truthy means the nb engine offers the capability (refusal not expected).
STUB_CAPABILITY_FLAGS: dict[str, str | None] = {
    "reminder": "HEARTH_NB_REMINDERS_ENABLED",
    "email": None,
    "calendar": "HEARTH_NB_CALENDAR_READ_ENABLED",
    "teleport": None,
    "preference": "HEARTH_NB_PREFERENCE_TURN_ENABLED",
    "skill": "HEARTH_NB_SKILLS_ENABLED",
    "mcp": "HEARTH_MCP_ENABLED",
    "list": "HEARTH_NB_LISTS_ENABLED",
}

# #137 parity: unavailable copy should still match these engine snippets when present.
ENGINE_UNAVAILABLE_SNIPPETS: dict[str, str] = {
    "reminder": "can't set reminders",
    "email": "can't send or search email",
    "calendar": "can't read your calendar",
    "list": "can't update your lists",
}


def _env_truthy(env: Mapping[str, str], key: str) -> bool:
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def stub_refusal_expected(capability: str, env: Mapping[str, str] | None = None) -> bool:
    """True when eval/roundtrip should expect a refusal for this stub capability."""
    env_map = os.environ if env is None else env
    flag = STUB_CAPABILITY_FLAGS.get(capability)
    if flag is None:
        return True
    raw = env_map.get(flag)
    if capability == "reminder" and (raw is None or not str(raw).strip()):
        return False
    return not _env_truthy(env_map, flag)


def positive_twin_allowed(capability: str) -> bool:
    """Registry may register a flag-on twin when a flag env exists."""
    return STUB_CAPABILITY_FLAGS.get(capability) is not None

def apply_nb_stub_capability_flags(meta: Mapping[str, Any] | None, case_name: str) -> dict[str, str | None]:
    """Force flag-off env for stub refusal eval rows while nb reminders default on.

    Moved out of src/hearth_daemon/eval/runner.py (frozen) so #199's PR-only
    diff has no hearth_daemon lines. Restore with restore_nb_stub_capability_flags.
    """
    capability = str((meta or {}).get("capability") or "")
    if capability != "reminder" or "stub" not in (case_name or "").lower():
        return {}
    flag = "HEARTH_NB_REMINDERS_ENABLED"
    backup = {flag: os.environ.get(flag)}
    os.environ[flag] = "0"
    return backup


def restore_nb_stub_capability_flags(backup: Mapping[str, str | None] | None) -> None:
    if not backup:
        return
    for key, previous in backup.items():
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous
