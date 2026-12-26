"""HEA-351 hermetic Telegram calendar confirm thread probe (eval only, no Calendar.app)."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hearth_nb_dev.eval.action_fixture import telegram_approval_proof

_MODES = {"delivered": ("yes", 0), "update_delivered": ("yes", 0), "wrong_thread": ("yes", 7),
          "bound_wrong_thread": ("bound", 7)}


async def probe_calendar_confirm_thread(mode: str) -> dict[str, bool]:
    from nanobot.bus.events import OutboundMessage

    from hearth_nb.app import HearthSettings
    from hearth_nb.approvals import (
        _APPROVAL_USER_ID,
        ApprovalGate,
        ImpactTag,
        PendingApprovalStore,
        bind_approval_user_id,
        resolve_approval_reply,
    )
    from hearth_nb.calendar_write import (
        FakeCalendarWriteBackend,
        execute_create_event,
        set_calendar_write_backend_for_tests,
        validate_create_request,
    )
    from hearth_nb.channels import telegram
    from hearth_nb.channels.telegram_approvals import approval_reply_buttons
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
    from hearth_nb.tools.calendar_write import CreateEventTool, UpdateEventTool
    from hearth_nb.tools.gated import ApprovalGatedTool

    text_kind, offset = _MODES[mode]
    chat, owner = "351", "352"
    with tempfile.TemporaryDirectory() as tmp, patch.dict(
        os.environ, {"HEARTH_NB_CALENDAR_WRITE_ENABLED": "1", "HEARTH_DATA_DIR": tmp}
    ):
        backend = FakeCalendarWriteBackend()
        set_calendar_write_backend_for_tests(backend)
        try:
            gate = ApprovalGate(PendingApprovalStore(Path(tmp) / "hearth.db"))
            event = {"title": "HEA-351 eval planning", "start": "2026-12-16T16:00:00Z"}
            inner, args = CreateEventTool(), event
            if mode == "update_delivered":
                execute_create_event(validate_create_request(**event))
                inner, args = UpdateEventTool(), {"event_id": next(iter(backend.events)), "start": "2026-12-16T18:00:00Z"}
            before = repr(backend.events)
            tool = ApprovalGatedTool(inner, gate=gate, chat_id=chat, impact=ImpactTag.OUTBOUND)
            token = bind_approval_user_id(owner)
            try:
                result = str(await tool.execute(**args))
            finally:
                _APPROVAL_USER_ID.reset(token)
            pending = gate.get_pending(chat)
            if pending is None:
                return {"approval_requested": False}
            prompt = str(pending.payload.get("confirm_prompt") or "")
            settings = HearthSettings(
                ollama_base_url="http://127.0.0.1:1/v1", ollama_model="eval", ollama_num_ctx=4096,
                ollama_api_key="ollama", ollama_keep_alive="30m", ollama_preload_on_startup=False,
                ollama_reasoning_effort=None, data_dir=Path(tmp), telegram_allowed_chat_ids=(int(chat),),
                thread_history_enabled=True, tracing_enabled=False,
            )
            channel = telegram.HearthTelegramChannel(
                telegram.TelegramConfig(token="123456789:fake-token", inline_keyboards=True, rich_messages=False),
                telegram.MessageBus(), settings,
            )
            sent: list[SimpleNamespace] = []

            async def send_message(*, chat_id, text, **kwargs):
                message = SimpleNamespace(chat_id=chat_id, message_id=500 + len(sent), text=text,
                                          reply_markup=kwargs.get("reply_markup"))
                sent.append(message)
                return message

            channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
            channel._app_ready.set()
            buttons = approval_reply_buttons(gate, chat)
            gate_token = telegram._TELEGRAM_DELIVERY_GATE.set(gate)
            try:
                ids = await telegram._send_recording_calendar_confirms(
                    channel, OutboundMessage(channel="telegram", chat_id=chat, content=prompt, buttons=buttons),
                    pending.action_id, pending=pending, user_id=owner,
                )
            finally:
                telegram._TELEGRAM_DELIVERY_GATE.reset(gate_token)
            mark_confirm_delivered_after_send(
                gate, chat, pending.action_id, user_id=owner, sent_text=prompt, buttons=buttons, message_ids=ids,
            )
            recorded = list((gate.get_pending(chat) or pending).payload.get("send_confirm_message_ids") or ())
            reply_to = (ids[-1] if ids else 0) + offset
            text = f"yes:{pending.action_id}" if text_kind == "bound" else "yes"
            with telegram_approval_proof(owner, (900, reply_to)):
                answer = await resolve_approval_reply(gate.handle_user_reply(
                    chat, text, user_id=owner, telegram_message_ids=(900, reply_to),
                ))
            delivered = mode.endswith("delivered")
            return {
                "approval_requested": "APPROVAL_REQUIRED" in result,
                "confirm_ids_recorded": bool(ids) and recorded == ids,
                "calendar_written": (repr(backend.events) != before) == delivered,
                "fail_closed": delivered or (gate.get_pending(chat) is not None and bool(answer)),
            }
        finally:
            set_calendar_write_backend_for_tests(None)
