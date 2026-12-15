"""Hermetic recording send backend for HEA-53 nb eval rows."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_HOOK_INSTALLED = False
_MULTITURN_PATCHED = False


def _clear_approval_gate_cache() -> None:
    from hearth_nb.channels import telegram_approvals

    telegram_approvals._GATES.clear()


def _eval_approval_gate() -> Any:
    from hearth_nb.app import load_settings
    from hearth_nb.channels.telegram_approvals import approval_gate_for

    return approval_gate_for(load_settings())


def _mark_pending_send_confirm_delivered(chat_id: str, reply: str) -> None:
    gate = _eval_approval_gate()
    pending = gate.get_pending(str(chat_id))
    if pending is None or pending.action_type != "send_outbound_message":
        return
    from hearth_nb.approvals import current_approval_user_id
    from hearth_nb.shortcut_reply import mark_confirm_delivered_for_outbound_reply

    body = reply or str(pending.payload.get("confirm_prompt") or "")
    mark_confirm_delivered_for_outbound_reply(
        gate,
        str(chat_id),
        body,
        user_id=pending.user_id or current_approval_user_id(str(chat_id)),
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
        _mark_pending_send_confirm_delivered(str(chat_id), reply)
        return out

    runner.EvalRuntime.run_turn = _wrapped_run_turn  # type: ignore[method-assign]
    runner.EvalRuntime._hearth_send_eval_wrap = True  # type: ignore[attr-defined]
    _HOOK_INSTALLED = True


def apply_send_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta or not meta.get("send_eval_fixture"):
        return False
    from hearth_nb.send.backend import recording_backend
    from hearth_nb.send.delivery_approval import reset_send_delivery_tokens_for_tests

    reset_send_delivery_tokens_for_tests()
    recording_backend().reset()
    _clear_approval_gate_cache()
    ensure_send_eval_multiturn_allowed()
    install_send_eval_run_turn_hook()
    return True


def clear_send_eval_fixture() -> None:
    from hearth_nb.send.backend import recording_backend

    recording_backend().reset()
    _clear_approval_gate_cache()