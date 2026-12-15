"""Hermetic recording send backend for HEA-53 nb eval rows."""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

_original_run_turn = None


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


def mark_send_eval_confirm_delivered(
    gate: Any, chat_id: str, reply: str, *, user_id: str | None = None
) -> None:
    """Simulate delivery only when the eval output includes the draft's confirm prompt."""
    from hearth_nb.secret_redaction import redact_secrets

    pending = gate.get_pending(chat_id)
    if pending is None or pending.action_type != "send_outbound_message":
        return
    prompt = str(pending.payload.get("confirm_prompt") or "").strip()
    # Finalized eval replies can redact contact details in otherwise intact prompts.
    if prompt and (prompt in reply or redact_secrets(prompt) in reply):
        gate.mark_confirm_delivered(
            pending.action_id, chat_id=chat_id, user_id=user_id or pending.user_id
        )


def install_send_eval_run_turn_hook() -> None:
    global _original_run_turn
    if _original_run_turn is not None:
        return
    import hearth_daemon.eval.runner as runner

    _orig_run_turn = runner.EvalRuntime.run_turn

    async def _wrapped_run_turn(
        self, chat_id: str, prompt: str, *, inbound_document: Any | None = None
    ):
        out = await _orig_run_turn(self, chat_id, prompt, inbound_document=inbound_document)
        with _hearth_db_for_runtime(self) as db_path:
            if db_path:
                mark_send_eval_confirm_delivered(
                    _eval_approval_gate(self), str(chat_id), out.reply
                )
        return out

    runner.EvalRuntime.run_turn = _wrapped_run_turn  # type: ignore[method-assign]
    _original_run_turn = _orig_run_turn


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
    install_send_eval_run_turn_hook()
    return True


def clear_send_eval_fixture() -> None:
    global _original_run_turn
    if _original_run_turn is not None:
        from hearth_daemon.eval.runner import EvalRuntime

        EvalRuntime.run_turn = _original_run_turn  # type: ignore[method-assign]
        _original_run_turn = None

    from hearth_nb.send.backend import recording_backend
    from hearth_nb.send.delivery_approval import reset_send_delivery_tokens_for_tests
    from hearth_nb.send.sent_keys import reset_sent_keys_for_tests

    reset_send_delivery_tokens_for_tests()
    reset_sent_keys_for_tests()
    recording_backend().reset()
    _clear_approval_gate_cache()
