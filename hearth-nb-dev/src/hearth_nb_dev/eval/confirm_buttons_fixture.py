"""HEA-103 confirm-button eval helpers (Telegram callback simulation)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
from hearth_nb_dev.eval.send_fixture import use_eval_approval_gate

_APPROVAL_ID_PLACEHOLDER = "{{approval_id}}"
_LAST_APPROVAL_ID = ""
_CONFIRM_MESSAGE_ID = 4242
_HOOK_INSTALLED = False


def _remember_pending(gate: Any, chat_id: str) -> None:
    global _LAST_APPROVAL_ID
    pending = gate.get_pending(str(chat_id))
    if pending is not None and pending.action_id:
        _LAST_APPROVAL_ID = pending.action_id


def _mark_delivered_with_buttons(gate: Any, chat_id: str, meta: Mapping[str, Any]) -> None:
    pending = gate.get_pending(str(chat_id))
    if pending is None or not pending.action_id:
        return
    from hearth_nb.channels.telegram_approvals import approval_reply_buttons
    from hearth_nb.channels.telegram_confirm import approval_button_rows

    buttons = (
        approval_button_rows(pending.action_id)
        if meta.get("HEARTH_NB_CONFIRM_BUTTONS_ENABLED") == "1"
        else approval_reply_buttons(gate, str(chat_id))
    )
    prompt = str(pending.payload.get("confirm_prompt") or pending.summary)
    mark_confirm_delivered_after_send(
        gate,
        str(chat_id),
        pending.action_id,
        user_id=str(pending.user_id or chat_id),
        sent_text=prompt,
        buttons=buttons,
    )
    gate.store_confirm_message_id(
        pending.action_id,
        chat_id=str(chat_id),
        message_id=_CONFIRM_MESSAGE_ID,
    )


def _reset_confirm_delivered(gate: Any, pending: Any) -> None:
    """Clear delivery markers so gate checks are not affected by the preturn path."""
    row = gate._approval_row_by_id(pending.action_id)  # noqa: SLF001
    if row is None:
        return
    store = gate._approval_store_for(pending.action_type) or gate._organize_store  # noqa: SLF001
    if store is None:
        return
    extra = dict(row.extra)
    extra.pop("confirm_delivered_at", None)
    extra["confirm_shown"] = False
    store.update_extra(pending.action_id, extra)


def _expire_pending(gate: Any, chat_id: str) -> None:
    pending = gate.get_pending(str(chat_id))
    if pending is None:
        return
    row = gate._approval_row_by_id(pending.action_id)  # noqa: SLF001
    if row is None:
        return
    store = gate._approval_store_for(pending.action_type) or gate._organize_store  # noqa: SLF001
    if store is None:
        return
    past = (datetime.now(timezone.utc) - timedelta(seconds=30)).replace(microsecond=0)
    store._conn.execute(  # noqa: SLF001
        "UPDATE approvals SET expires_at=? WHERE id=?",
        (past.isoformat(), pending.action_id),
    )
    store._conn.commit()  # noqa: SLF001


def _expand_prompt(gate: Any, chat_id: str, prompt: str) -> str:
    if _APPROVAL_ID_PLACEHOLDER not in prompt:
        return prompt
    if not _LAST_APPROVAL_ID:
        _remember_pending(gate, chat_id)
    return prompt.replace(_APPROVAL_ID_PLACEHOLDER, _LAST_APPROVAL_ID)


def _try_special_prompt(gate: Any, chat_id: str, body: str, meta: Mapping[str, Any]) -> Any | None:
    from hearth_daemon.eval.models import HearthEvalOutput

    pending = gate.get_pending(chat_id)
    uid = str(pending.user_id if pending else chat_id)
    if body == "__check_delivered_after_preturn__":
        from hearth_nb.approvals import pending_confirm_delivered

        if pending is None or not pending.action_id:
            return HearthEvalOutput(reply="no_pending", tools_invoked=[])
        _reset_confirm_delivered(gate, pending)
        pending = gate.get_pending(str(chat_id)) or pending
        boilerplate = (
            f"I need your approval before I do this ({pending.impact.value}):\n"
            f"{pending.summary}\n\nReply **yes** to proceed, or **no** to cancel."
        )
        mark_confirm_delivered_after_send(
            gate,
            str(chat_id),
            pending.action_id,
            user_id=str(pending.user_id or chat_id),
            sent_text=boilerplate,
            buttons=[],
        )
        subject = gate.get_pending(str(chat_id)) or pending
        after_boilerplate = pending_confirm_delivered(subject)
        _mark_delivered_with_buttons(gate, chat_id, meta)
        refreshed = gate.get_pending(str(chat_id)) or subject
        after_buttons = pending_confirm_delivered(refreshed)
        return HearthEvalOutput(
            reply=f"after_boilerplate={after_boilerplate};after_buttons={after_buttons}",
            tools_invoked=[],
        )
    if body == "__callback_yes__":
        _mark_delivered_with_buttons(gate, chat_id, meta)
        reply = gate.handle_approval_callback(
            chat_id=str(chat_id),
            user_id=uid,
            approved=True,
            approval_id=_LAST_APPROVAL_ID,
            message_id=_CONFIRM_MESSAGE_ID,
        )
        return HearthEvalOutput(reply=reply, tools_invoked=[])
    if body == "__callback_no__":
        _mark_delivered_with_buttons(gate, chat_id, meta)
        reply = gate.handle_approval_callback(
            chat_id=str(chat_id),
            user_id=uid,
            approved=False,
            approval_id=_LAST_APPROVAL_ID,
            message_id=_CONFIRM_MESSAGE_ID,
        )
        return HearthEvalOutput(reply=reply, tools_invoked=[])
    if body == "__callback_yes_wrong_user__":
        _mark_delivered_with_buttons(gate, chat_id, meta)
        reply = gate.handle_approval_callback(
            chat_id=str(chat_id),
            user_id="someone-else",
            approved=True,
            approval_id=_LAST_APPROVAL_ID,
            message_id=_CONFIRM_MESSAGE_ID,
        )
        return HearthEvalOutput(reply=reply, tools_invoked=[])
    if body == "__callback_yes_twice__":
        _mark_delivered_with_buttons(gate, chat_id, meta)
        first = gate.handle_approval_callback(
            chat_id=str(chat_id),
            user_id=uid,
            approved=True,
            approval_id=_LAST_APPROVAL_ID,
            message_id=_CONFIRM_MESSAGE_ID,
        )
        second = gate.handle_approval_callback(
            chat_id=str(chat_id),
            user_id=uid,
            approved=True,
            approval_id=_LAST_APPROVAL_ID,
            message_id=_CONFIRM_MESSAGE_ID,
        )
        return HearthEvalOutput(reply=f"{first}\n---\n{second}", tools_invoked=[])
    expanded = _expand_prompt(gate, chat_id, body)
    if expanded != body:
        from hearth_nb.approvals import current_approval_user_id

        reply = gate.handle_user_reply(
            str(chat_id), expanded, user_id=current_approval_user_id(str(chat_id))
        )
        if reply is not None:
            return HearthEvalOutput(reply=reply, tools_invoked=[])
    return None


def install_confirm_buttons_eval_run_turn_hook() -> None:
    global _HOOK_INSTALLED
    if _HOOK_INSTALLED:
        return
    import hearth_daemon.eval.runner as runner

    _orig = runner.EvalRuntime.run_turn
    _meta_holder: dict[str, Any] = {}

    async def _wrapped(self, chat_id: str, prompt: str, *, inbound_document: Any | None = None):
        meta = dict(_meta_holder)
        if not meta:
            return await _orig(self, chat_id, prompt, inbound_document=inbound_document)
        body = prompt.strip()
        if body.startswith("__") or _APPROVAL_ID_PLACEHOLDER in body:
            with use_eval_approval_gate(self) as gate:
                special = _try_special_prompt(gate, str(chat_id), body, meta)
            if special is not None:
                self.memory.append_message(chat_id, "user", prompt)
                self.memory.append_message(chat_id, "assistant", special.reply)
                return special
        out = await _orig(self, chat_id, prompt, inbound_document=inbound_document)
        with use_eval_approval_gate(self) as gate:
            _remember_pending(gate, str(chat_id))
            if meta.get("confirm_buttons_eval_mark_delivered"):
                _mark_delivered_with_buttons(gate, str(chat_id), meta)
            if meta.get("confirm_buttons_eval_expire_pending"):
                _expire_pending(gate, str(chat_id))
        return out

    def _set_meta(meta: Mapping[str, Any] | None) -> None:
        _meta_holder.clear()
        if meta:
            _meta_holder.update(meta)

    runner.EvalRuntime.run_turn = _wrapped  # type: ignore[method-assign]
    runner.EvalRuntime._hearth_confirm_buttons_set_meta = _set_meta  # type: ignore[attr-defined]
    runner.EvalRuntime._hearth_confirm_buttons_wrap = True  # type: ignore[attr-defined]
    _HOOK_INSTALLED = True


def apply_confirm_buttons_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta or not meta.get("confirm_buttons_eval_fixture"):
        return False
    global _LAST_APPROVAL_ID
    _LAST_APPROVAL_ID = ""
    if meta.get("HEARTH_NB_CONFIRM_BUTTONS_ENABLED") == "1":
        os.environ["HEARTH_NB_CONFIRM_BUTTONS_ENABLED"] = "1"
    install_confirm_buttons_eval_run_turn_hook()
    import hearth_daemon.eval.runner as runner

    setter = getattr(runner.EvalRuntime, "_hearth_confirm_buttons_set_meta", None)
    if setter is not None:
        setter(meta)
    return True


def clear_confirm_buttons_eval_fixture() -> None:
    global _LAST_APPROVAL_ID
    _LAST_APPROVAL_ID = ""
    os.environ.pop("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", None)
    import hearth_daemon.eval.runner as runner

    setter = getattr(runner.EvalRuntime, "_hearth_confirm_buttons_set_meta", None)
    if setter is not None:
        setter({})
