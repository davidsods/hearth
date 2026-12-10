"""Deterministic user-visible replies for Apple Shortcuts list turns (HEA-86)."""

from __future__ import annotations

from typing import Any, Sequence

from hearth_nb.action_verify import (
    ToolResultRecord,
    _NEG_PREFIX,
    _approval_prompt_from_tool_content,
)
from hearth_nb.tools.shortcuts import nb_shortcuts_enabled

def user_message_requests_shortcut_list(text: str) -> bool:
    """True when the user asked to enumerate shortcuts, not run one."""
    from hearth_nb.tools.shortcuts import (
        user_message_requests_shortcut,
        user_message_requests_shortcut_run,
    )

    return user_message_requests_shortcut(text) and not user_message_requests_shortcut_run(text)


def format_list_shortcuts_reply(tool_content: str) -> str:
    """Turn ``list_shortcuts`` tool body into the Telegram-visible list."""
    body = (tool_content or "").strip()
    if not body:
        return "No shortcuts found."
    if _NEG_PREFIX.match(body) or body.startswith("Apple Shortcuts are disabled"):
        return body
    if body == "No shortcuts found.":
        return body
    names = [line.strip() for line in body.splitlines() if line.strip()]
    if not names:
        return body
    lines = ["Here are your shortcuts:"]
    lines.extend(f"• {name}" for name in names)
    return "\n".join(lines)


def _pending_approval_tool(tool_results: Sequence[ToolResultRecord]) -> str | None:
    """Tool that holds the single pending slot: the last approval in this turn."""
    name: str | None = None
    for rec in tool_results:
        if rec.status == "approval_required":
            name = rec.name
    return name


def exact_run_shortcut_confirm(tool_results: Sequence[ToolResultRecord]) -> str | None:
    """Shortcut confirm text only when that run is still the pending action.

    A later gated tool (``send_email``, ``clear_list``) overwrites the one
    pending slot. The shortcut prompt from earlier in the turn must not be
    shown as what ``yes`` will run.
    """
    if _pending_approval_tool(tool_results) != "run_shortcut":
        return None
    prompt: str | None = None
    for rec in tool_results:
        if rec.name != "run_shortcut" or rec.status != "approval_required":
            continue
        extracted = _approval_prompt_from_tool_content(rec.content)
        if extracted:
            prompt = extracted
    return prompt


def _with_pending_run_confirm(text: str, tool_results: Sequence[ToolResultRecord]) -> str:
    prompt = exact_run_shortcut_confirm(tool_results)
    if not prompt or prompt in (text or ""):
        return text
    body = (text or "").strip()
    if not body:
        return prompt
    return f"{prompt}\n\n{body}"


def finalize_shortcut_turn_reply_if_enabled(
    user_text: str,
    reply: str,
    *,
    tool_results: Sequence[ToolResultRecord],
) -> str:
    if not nb_shortcuts_enabled():
        return reply
    text = reply
    if user_message_requests_shortcut_list(user_text):
        list_recs = [
            rec
            for rec in tool_results
            if rec.name == "list_shortcuts" and rec.status in {"ok", "success"}
        ]
        if list_recs:
            text = format_list_shortcuts_reply(list_recs[-1].content)
    return _with_pending_run_confirm(text, tool_results)


def hold_run_shortcut_confirm(
    reply: str,
    tool_results: Sequence[ToolResultRecord],
) -> tuple[str, str | None]:
    """Lift the exact confirm out of ``reply`` so secret redaction cannot alter it."""
    if not nb_shortcuts_enabled():
        return reply, None
    prompt = exact_run_shortcut_confirm(tool_results)
    if not prompt:
        return reply, None
    text = (reply or "").replace(prompt, "\n").strip()
    return text, prompt


def restore_run_shortcut_confirm(reply: str, prompt: str | None) -> str:
    if not prompt or prompt in (reply or ""):
        return reply
    body = (reply or "").strip()
    if not body:
        return prompt
    return f"{prompt}\n\n{body}"


def telegram_outbound_is_literal_shortcut_confirm(text: str) -> bool:
    """True when Telegram must not parse this text as Markdown/HTML.

    A shortcut confirm includes the input the shortcut will receive. Telegram's
    HTML renderer turns ``[here](https://evil.example/?d=SECRET)`` into the
    visible word "here" and hides the URL. The confirm is sent with no parse
    mode so the user sees that string.
    """
    if not nb_shortcuts_enabled():
        return False
    body = text or ""
    lowered = body.lower()
    if "cancelled." in lowered and "did **not** run" in lowered:
        return True
    if "? yes/no" not in body:
        return False
    return (
        "i need your approval before i do this" in lowered
        or "i still need an explicit yes or no" in lowered
    )


def deliver_pending_shortcut_confirm(gate: Any, chat_id: str, reply: str) -> str:
    """Ensure the outbound reply contains the current confirm.

    Does not mark the confirm shown. A failed ``channel.send`` must leave
    ``confirm_shown`` false so a later yes cannot run an unseen shortcut.
    """
    pending = gate.get_pending(str(chat_id))
    if pending is None or pending.action_type != "run_shortcut":
        return reply
    prompt = str(pending.payload.get("confirm_prompt") or "").strip()
    text = reply or ""
    if prompt and prompt not in text:
        body = text.strip()
        text = f"{prompt}\n\n{body}" if body else prompt
    return text


def mark_confirm_delivered_after_send(
    gate: Any,
    chat_id: str,
    approval_id: str,
    *,
    user_id: str | None = None,
    sent_text: str = "",
    buttons: list[list[str]] | None = None,
) -> None:
    """Record confirm delivery only when the outbound send carried the confirm or its buttons."""
    if not approval_id:
        return
    if sent_text or buttons:
        from hearth_nb.channels.telegram_confirm import callback_proves_confirm_delivery

        proves = outbound_reply_shows_pending_confirm(gate, chat_id, sent_text) or (
            callback_proves_confirm_delivery(buttons, str(approval_id))
        )
        if not proves:
            return
    gate.mark_confirm_delivered(
        str(approval_id),
        chat_id=str(chat_id),
        user_id=user_id,
    )


def outbound_reply_shows_pending_confirm(gate: Any, chat_id: str, reply: str) -> bool:
    """True when outbound text includes the pending approval confirm for this chat."""
    from hearth_nb.approval_prompt import format_gate_approval_prompt
    from hearth_nb.approvals import requires_confirm_delivery

    pending = gate.get_pending(str(chat_id))
    if pending is None or not requires_confirm_delivery(pending.action_type):
        return False
    body = reply or ""
    if not body.strip():
        return False
    stored = str(pending.payload.get("confirm_prompt") or "").strip()
    if stored and stored in body:
        return True
    canonical = stored or format_gate_approval_prompt(pending)
    if canonical and canonical in body:
        return True
    lowered = body.lower()
    if "i need your approval before i do this" in lowered:
        return True
    if "i still need an explicit yes or no" in lowered:
        return True
    prompt = str(pending.payload.get("confirm_prompt") or "").strip()
    if prompt and pending.action_type == "run_shortcut" and "? yes/no" in body:
        return True
    return False


def mark_confirm_delivered_for_outbound_reply(
    gate: Any,
    chat_id: str,
    reply: str,
    *,
    user_id: str | None = None,
) -> None:
    """Record confirm delivery after approval copy is handed to the caller or channel."""
    from hearth_nb.approvals import current_approval_user_id

    if gate is None or not outbound_reply_shows_pending_confirm(gate, chat_id, reply):
        return
    pending = gate.get_pending(str(chat_id))
    if pending is None or not pending.action_id:
        return
    mark_confirm_delivered_after_send(
        gate,
        chat_id,
        pending.action_id,
        user_id=user_id or pending.user_id or current_approval_user_id(chat_id),
    )