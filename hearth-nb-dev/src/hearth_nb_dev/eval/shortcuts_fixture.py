"""Hermetic fake ``shortcuts`` CLI for HEA-86 nb eval rows."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from unittest.mock import patch

from hearth_nb.tools import shortcuts as shortcuts_mod

_APPROVAL_ID_PLACEHOLDER = "{{approval_id}}"
_LAST_APPROVAL_ID = ""
_HOOK_INSTALLED = False


class _EvalShortcutsRunner:
    def __init__(self, meta: Mapping[str, Any]) -> None:
        self._meta = meta
        self.list_body = str(
            meta.get("shortcuts_eval_list")
            or (
                "Hearth Test\t11111111-1111-1111-1111-111111111111\n"
                "Lights On\t22222222-2222-2222-2222-222222222222\n"
            )
        )
        self.runs: list[list[str]] = []
        self._hang = bool(meta.get("shortcuts_eval_hang_on_run"))

    def invoke(self, argv: list[str], *, timeout: float) -> tuple[int, str, str]:
        del timeout
        if argv[:1] == ["list"]:
            return 0, self.list_body, ""
        if argv[:1] == ["run"]:
            self.runs.append(list(argv))
            if self._hang:
                raise TimeoutError("shortcuts CLI timed out after 60s")
            ident = argv[1] if len(argv) > 1 else ""
            return 0, f"ran:{ident}", ""
        return 127, "", f"unexpected argv {argv!r}"


_RUNNER: _EvalShortcutsRunner | None = None
_MULTITURN_PATCHED = False


def shortcut_fixture_uses_mock(meta: Mapping[str, Any]) -> bool:
    return bool(meta.get("shortcuts_eval_fixture") and meta.get("mock_reply") is not None
                and not meta.get("mock_call_tools"))


def ensure_shortcuts_eval_multiturn_allowed() -> None:
    """Allow ``preturns`` on nb for HEA-86 feature rows (eval gap override)."""
    global _MULTITURN_PATCHED
    if _MULTITURN_PATCHED:
        return
    import hearth_daemon.eval.nb_engine_support as support

    _orig = support._nb_multiturn_setup_allowed

    def _wrapped(meta: dict, parsed: object, label: str) -> bool:
        from hearth_daemon.eval.models import HearthEvalInputs

        assert isinstance(parsed, HearthEvalInputs)
        if label == "pre_turns" and meta.get("shortcuts_eval_fixture") and parsed.pre_turns:
            return True
        return _orig(meta, parsed, label)

    support._nb_multiturn_setup_allowed = _wrapped
    _MULTITURN_PATCHED = True


def _clear_approval_gate_cache() -> None:
    from hearth_nb.channels import telegram_approvals

    telegram_approvals._GATES.clear()


def _eval_approval_gate() -> Any:
    """Match ``agent_entry`` / ``chat()``: gate keyed off ``load_settings()`` + ``HEARTH_HEARTH_DB``."""
    from hearth_nb.app import load_settings
    from hearth_nb.channels.telegram_approvals import approval_gate_for

    return approval_gate_for(load_settings())


def _remember_shortcut_approval_id(chat_id: str) -> None:
    global _LAST_APPROVAL_ID
    try:
        gate = _eval_approval_gate()
        pending = gate.get_pending(str(chat_id))
        if pending is not None and pending.action_type == "run_shortcut" and pending.action_id:
            _LAST_APPROVAL_ID = pending.action_id
            return
        if gate._persisted:
            aid = gate.store.latest_run_shortcut_id(str(chat_id))
            if aid:
                _LAST_APPROVAL_ID = aid
    except Exception:
        return


def _expand_prompt_placeholders(prompt: str, *, chat_id: str = "") -> str:
    if _APPROVAL_ID_PLACEHOLDER not in prompt:
        return prompt
    approval_id = _LAST_APPROVAL_ID
    if not approval_id and chat_id:
        _remember_shortcut_approval_id(chat_id)
        approval_id = _LAST_APPROVAL_ID
    return prompt.replace(_APPROVAL_ID_PLACEHOLDER, approval_id)


def _try_bound_shortcut_approval_reply(chat_id: str, text: str) -> Any | None:
    """Deterministic approval outcomes for ``yes:<id>`` / ``no:<id>`` in nb eval."""
    from hearth_nb.approvals import current_approval_user_id, parse_bound_confirmation

    parsed = parse_bound_confirmation(text)
    if parsed is None or not parsed[1]:
        return None
    gate = _eval_approval_gate()
    uid = str(current_approval_user_id(str(chat_id)))
    reply = gate.handle_user_reply(str(chat_id), text, user_id=uid)
    if reply is None:
        return None
    from hearth_daemon.eval.models import HearthEvalOutput

    return HearthEvalOutput(reply=reply, tools_invoked=[])


def install_shortcuts_eval_run_turn_hook() -> None:
    global _HOOK_INSTALLED
    if _HOOK_INSTALLED:
        return
    import hearth_daemon.eval.runner as runner

    _orig_run_turn = runner.EvalRuntime.run_turn

    async def _wrapped_run_turn(self, chat_id: str, prompt: str, *, inbound_document: Any | None = None):
        if _RUNNER is None:
            return await _orig_run_turn(self, chat_id, prompt, inbound_document=inbound_document)
        expanded = _expand_prompt_placeholders(prompt, chat_id=str(chat_id))
        track_approval = bool(_RUNNER._meta.get("shortcuts_eval_track_approval_id"))
        if track_approval:
            bound_out = _try_bound_shortcut_approval_reply(str(chat_id), expanded)
            if bound_out is not None:
                self.memory.append_message(chat_id, "user", expanded)
                self.memory.append_message(chat_id, "assistant", bound_out.reply)
                return bound_out
        config = self.config
        if config.test_model is not None and shortcut_fixture_uses_mock(_RUNNER._meta):
            from hearth_nb_dev.eval.nb_mock_replay import arm_in_process_recorded_reply, reset_in_process_recorded_reply

            token = arm_in_process_recorded_reply({**_RUNNER._meta, "nb_recorded_reply": True})
            self.config = replace(config, test_model=None)
            try:
                with patch.dict(os.environ, {"HEARTH_DATA_DIR": str(self.db_path.parent / "nb-shortcuts")}):
                    out = await _orig_run_turn(self, chat_id, expanded, inbound_document=inbound_document)
            finally:
                self.config = config
                reset_in_process_recorded_reply(token)
        else:
            out = await _orig_run_turn(self, chat_id, expanded, inbound_document=inbound_document)
        if track_approval:
            _remember_shortcut_approval_id(str(chat_id))
        return out

    runner.EvalRuntime.run_turn = _wrapped_run_turn  # type: ignore[method-assign]
    runner.EvalRuntime._hearth_shortcuts_eval_wrap = True  # type: ignore[attr-defined]
    _HOOK_INSTALLED = True


def clear_shortcuts_eval_run_turn_hook() -> None:
    global _LAST_APPROVAL_ID
    _LAST_APPROVAL_ID = ""


def apply_shortcuts_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta or not meta.get("shortcuts_eval_fixture"):
        return False
    global _RUNNER, _LAST_APPROVAL_ID
    _LAST_APPROVAL_ID = ""
    _clear_approval_gate_cache()
    if meta.get("shortcuts_eval_flag_off"):
        os.environ.pop("HEARTH_NB_SHORTCUTS_ENABLED", None)
    _RUNNER = _EvalShortcutsRunner(meta)
    shortcuts_mod.set_shortcuts_runner_for_tests(_RUNNER)
    ensure_shortcuts_eval_multiturn_allowed()
    if meta.get("shortcuts_eval_track_approval_id") or shortcut_fixture_uses_mock(meta):
        install_shortcuts_eval_run_turn_hook()
    return True


def clear_shortcuts_eval_fixture() -> None:
    global _RUNNER, _LAST_APPROVAL_ID
    _RUNNER = None
    _LAST_APPROVAL_ID = ""
    shortcuts_mod.set_shortcuts_runner_for_tests(None)
    _clear_approval_gate_cache()
    clear_shortcuts_eval_run_turn_hook()


def shortcuts_eval_run_count() -> int:
    if _RUNNER is None:
        return 0
    return len(_RUNNER.runs)
