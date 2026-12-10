"""Hermetic fake EventKit Apple Reminders backend for HEA-256 nb eval rows."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from hearth_nb.apple_reminders import FakeAppleRemindersBackend, set_apple_reminders_backend_for_tests


_APPROVAL_ID_PLACEHOLDER = "{{approval_id}}"
_LAST_APPROVAL_ID = ""
_RUNNER: FakeAppleRemindersBackend | None = None
_MULTITURN_PATCHED = False
_ENV_BACKUP: dict[str, str | None] = {}


def apple_reminders_eval_write_count() -> int:
    return len(_RUNNER.writes) if _RUNNER is not None else 0


def ensure_apple_reminders_eval_multiturn_allowed() -> None:
    global _MULTITURN_PATCHED
    if _MULTITURN_PATCHED:
        return
    import hearth_daemon.eval.nb_engine_support as support

    _orig = support._nb_multiturn_setup_allowed

    def _wrapped(meta: dict, parsed: object, label: str) -> bool:
        from hearth_daemon.eval.models import HearthEvalInputs

        assert isinstance(parsed, HearthEvalInputs)
        if label == "pre_turns" and meta.get("apple_reminders_eval_fixture") and parsed.pre_turns:
            return True
        return _orig(meta, parsed, label)

    support._nb_multiturn_setup_allowed = _wrapped
    _MULTITURN_PATCHED = True


def _clear_gate_cache() -> None:
    from hearth_nb.channels import telegram_approvals

    telegram_approvals._GATES.clear()


def apply_apple_reminders_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta or not meta.get("apple_reminders_eval_fixture"):
        return False
    global _RUNNER, _LAST_APPROVAL_ID, _ENV_BACKUP
    _LAST_APPROVAL_ID = ""
    _ENV_BACKUP = {}
    _clear_gate_cache()
    _flag = "HEARTH_NB_APPLE_REMINDERS_ENABLED"
    if meta.get("apple_reminders_eval_flag_off"):
        os.environ.pop(_flag, None)
    elif meta.get("flag") == _flag or meta.get("apple_reminders_eval_fixture"):
        _ENV_BACKUP.setdefault(_flag, os.environ.get(_flag))
        os.environ[_flag] = "1"
    for key in ("HEARTH_NB_REMINDERS_ENABLED", "HEARTH_NB_DENIED_REPLY_ENABLED"):
        if key in meta:
            _ENV_BACKUP[key] = os.environ.get(key)
            os.environ[key] = str(meta[key])
    if "HEARTH_NB_DENIED_REPLY_ENABLED" not in _ENV_BACKUP:
        _ENV_BACKUP["HEARTH_NB_DENIED_REPLY_ENABLED"] = os.environ.get(
            "HEARTH_NB_DENIED_REPLY_ENABLED"
        )
        os.environ["HEARTH_NB_DENIED_REPLY_ENABLED"] = "0"
    perm = str(meta.get("apple_reminders_eval_permission") or "granted")
    _RUNNER = FakeAppleRemindersBackend(permission=perm)
    set_apple_reminders_backend_for_tests(_RUNNER)
    clock = meta.get("apple_reminders_eval_now")
    if clock:
        from datetime import datetime

        from hearth_nb.apple_reminders import set_apple_reminders_clock_for_tests

        set_apple_reminders_clock_for_tests(datetime.fromisoformat(str(clock)))
    ensure_apple_reminders_eval_multiturn_allowed()
    return True


def clear_apple_reminders_eval_fixture() -> None:
    global _RUNNER, _LAST_APPROVAL_ID, _ENV_BACKUP
    _RUNNER = None
    _LAST_APPROVAL_ID = ""
    for key, previous in _ENV_BACKUP.items():
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous
    _ENV_BACKUP = {}
    set_apple_reminders_backend_for_tests(None)
    _clear_gate_cache()