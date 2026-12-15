"""Hermetic recording send backend for HEA-53 nb eval rows."""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

_HOOK_INSTALLED = False
_MULTITURN_PATCHED = False


def _clear_approval_gate_cache() -> None:
    from hearth_nb.channels import telegram_approvals

    telegram_approvals._GATES.clear()


@contextmanager
def _hearth_db_for_runtime(runtime: Any) -> Iterator[str | None]:
    db_path = str(getattr(runtime, "db_path", "") or "")
    if not db_path:
        yield None
        return
    from hearth_nb.settings import reload_settings

    hearth_db_prev = os.environ.get("HEARTH_HEARTH_DB")
    os.environ["HEARTH_HEARTH_DB"] = db_path
    reload_settings()
    try:
        yield db_path
    finally:
        if hearth_db_prev is None:
            os.environ.pop("HEARTH_HEARTH_DB", None)
        else:
            os.environ["HEARTH_HEARTH_DB"] = hearth_db_prev
        reload_settings()


def _eval_approval_gate(runtime: Any) -> Any:
    from dataclasses import replace

    from hearth_nb.app import load_settings
    from hearth_nb.channels.telegram_approvals import approval_gate_for

    nb_settings = load_settings()
    if nb_settings.thread_history_enabled:
        nb_settings = replace(nb_settings, data_dir=runtime.db_path.parent / "nb-agent")
    return approval_gate_for(nb_settings)


def _force_mark_send_confirm_delivered(
    runtime: Any, chat_id: str, reply: str = ""
) -> None:
    """Simulate Telegram confirm delivery after each preturn (eval is fail-closed on yes)."""
    with _hearth_db_for_runtime(runtime):
        db_path = str(getattr(runtime, "db_path", "") or "")
        if not db_path:
            return
        gate = _eval_approval_gate(runtime)
        pending = gate.get_pending(str(chat_id))
        if pending is None or pending.action_type != "send_outbound_message":
            return
        from hearth_nb.approvals import current_approval_user_id
        from hearth_nb.shortcut_reply import mark_confirm_delivered_for_outbound_reply

        body = (reply or "").strip() or str(pending.payload.get("confirm_prompt") or "")
        uid = pending.user_id or current_approval_user_id(str(chat_id))
        mark_confirm_delivered_for_outbound_reply(
            gate,
            str(chat_id),
            body,
            user_id=uid,
        )
        pending = gate.get_pending(str(chat_id))
        if pending is not None and pending.action_id:
            gate.mark_confirm_delivered(
                pending.action_id,
                chat_id=str(chat_id),
                user_id=uid,
            )


def ensure_send_eval_multiturn_allowed() -> None:
    global _MULTITURN_PATCHED
    if _MULTITURN_PATCHED:
        return
    import hearth_daemon.eval.nb_engine_support as support

    _orig = support._nb_multiturn_setup_allowed

    def _wrapped(meta: dict, parsed: object, label: str) -> bool:
        from hearth_daemon.eval.models import HearthEvalInputs

        assert isinstance(parsed, HearthEvalInputs)
        if label == "pre_turns" and meta.get("send_eval_fixture") and parsed.pre_turns:
            return True
        return _orig(meta, parsed, label)

    support._nb_multiturn_setup_allowed = _wrapped
    _MULTITURN_PATCHED = True


def install_send_eval_run_turn_hook() -> None:
    global _HOOK_INSTALLED
    if _HOOK_INSTALLED:
        return
    import hearth_daemon.eval.runner as runner

    _orig_run_turn = runner.EvalRuntime.run_turn

    async def _wrapped_run_turn(
        self, chat_id: str, prompt: str, *, inbound_document: Any | None = None
    ):
        out = await _orig_run_turn(self, chat_id, prompt, inbound_document=inbound_document)
        reply = getattr(out, "reply", str(out))
        _force_mark_send_confirm_delivered(self, str(chat_id), reply)
        return out

    runner.EvalRuntime.run_turn = _wrapped_run_turn  # type: ignore[method-assign]
    runner.EvalRuntime._hearth_send_eval_wrap = True  # type: ignore[attr-defined]
    _HOOK_INSTALLED = True


def apply_send_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta or not meta.get("send_eval_fixture"):
        return False
    from hearth_nb.send.backend import recording_backend
    from hearth_nb.send.delivery_approval import reset_send_delivery_tokens_for_tests
    from hearth_nb.send.sent_keys import reset_sent_keys_for_tests

    reset_send_delivery_tokens_for_tests()
    reset_sent_keys_for_tests()
    recording_backend().reset()
    _clear_approval_gate_cache()
    ensure_send_eval_multiturn_allowed()
    install_send_eval_run_turn_hook()
    return True


def clear_send_eval_fixture() -> None:
    from hearth_nb.send.backend import recording_backend
    from hearth_nb.send.delivery_approval import reset_send_delivery_tokens_for_tests
    from hearth_nb.send.sent_keys import reset_sent_keys_for_tests

    reset_send_delivery_tokens_for_tests()
    reset_sent_keys_for_tests()
    recording_backend().reset()
    _clear_approval_gate_cache()