"""Deterministic approval copy from gated tool args (HEA-224 / HEA-86)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Sequence

from hearth_nb.approvals_store import (
    APPLE_NOTES_WRITE_ACTION, BILLS_LEDGER_ACTION, BROWSER_APPROVAL_TOOLS, DATA_EXPORT_ACTION, IMAGE_TOOLKIT_ACTION, MEETING_FOLLOW_UP_ACTION, PDF_TOOLKIT_ACTION, PHOTO_LIST_ADD_ACTION,
    SAVED_ARTICLE_DELETE_ACTION, SHEET_EXPORT_ACTION, UPKEEP_LOG_ACTION, RECEIPT_VAULT_ACTION,
)
from hearth_nb.approvals_store import DECISION_MATRIX_SAVE_ACTION

if TYPE_CHECKING:
    from hearth_nb.action_verify import ToolResultRecord
    from hearth_nb.approvals import PendingAction

_PAYLOAD_META_KEYS = frozenset({
    "impact",
    "summary",
    "_hearth_chat_id",
    "_hearth_user_turn_text",
    "_hearth_source_message_id",
    "action_id",
    "supersedes_action_id",
    "confirm_shown",
    "confirm_prompt",
    "_hearth_shortcut_approved",
})

# Long shortcut input is still passed through in full. The confirm shows a
# prefix plus an explicit omitted-character count so the cut is visible.
CONFIRM_INPUT_MAX_CHARS = 400
# Same cap for every gated-tool arg rendered in approval copy (HEA-224).
GATED_ARG_DISPLAY_MAX_CHARS = CONFIRM_INPUT_MAX_CHARS


def _truncate_display_text(text: str, *, max_chars: int = GATED_ARG_DISPLAY_MAX_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    return f"{text[:max_chars]} [truncated, {omitted} chars not shown]"


def _format_arg_value(value: Any) -> str:
    if isinstance(value, (dict, list)):
        raw = json.dumps(value, sort_keys=True, separators=(",", ":"))
    elif isinstance(value, str):
        raw = repr(value)
    else:
        raw = repr(value)
    return _truncate_display_text(raw)


def format_pending_tool_args(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in sorted(payload):
        if key in _PAYLOAD_META_KEYS:
            continue
        val = payload[key]
        if val is None or val == "":
            continue
        parts.append(f"{key}={_format_arg_value(val)}")
    return ", ".join(parts)


def shortcut_cli_input_text(value: Any) -> str:
    """Text the ``shortcuts`` CLI will receive. Empty means no input is passed."""
    if value is None:
        return ""
    return str(value).strip()


def render_shortcut_input_for_confirm(value: Any) -> str | None:
    """Exact input for the confirm line, or a visible truncation of a long value."""
    text = shortcut_cli_input_text(value)
    if not text:
        return None
    if len(text) <= CONFIRM_INPUT_MAX_CHARS:
        return repr(text)
    omitted = len(text) - CONFIRM_INPUT_MAX_CHARS
    preview = text[:CONFIRM_INPUT_MAX_CHARS]
    return f"{preview!r} [truncated, {omitted} characters not shown]"


def approval_summary_for_gated_tool(tool_name: str, kwargs: dict[str, Any]) -> str:
    """Build approval summary from tool call args only — never model ``summary`` text."""
    if tool_name == DECISION_MATRIX_SAVE_ACTION:
        return f"Save {kwargs['name']} in Hearth’s files folder."
    if tool_name == PHOTO_LIST_ADD_ACTION:
        items = "\n".join(f"• {item!r}" for item in kwargs["items"])
        due = f" (due {kwargs['due_label']})" if kwargs.get("due_label") else ""
        return f"Add these items to your {kwargs['list_name']} list{due}:\n{items}"
    if tool_name == SHEET_EXPORT_ACTION:
        from hearth_nb.sheet_analysis import export_summary

        return export_summary(kwargs)
    if tool_name == PDF_TOOLKIT_ACTION:
        from hearth_nb.pdf_toolkit import approval_summary

        return approval_summary(kwargs)
    if tool_name == RECEIPT_VAULT_ACTION:
        from hearth_nb.receipt_vault import approval_summary

        return approval_summary(kwargs)
    if tool_name == UPKEEP_LOG_ACTION:
        from hearth_nb.upkeep_log import approval_summary

        return approval_summary(kwargs)
    if tool_name == BILLS_LEDGER_ACTION:
        from hearth_nb.bills_ledger import approval_summary

        return approval_summary(kwargs)
    if tool_name == DATA_EXPORT_ACTION:
        from hearth_nb.data_export import approval_summary

        return approval_summary(kwargs)
    if tool_name == IMAGE_TOOLKIT_ACTION:
        from hearth_nb.image_toolkit import approval_summary

        return approval_summary(kwargs)
    if tool_name == MEETING_FOLLOW_UP_ACTION:
        from hearth_nb.meeting_notes import approval_summary

        return approval_summary(kwargs)
    if tool_name == SAVED_ARTICLE_DELETE_ACTION:
        from hearth_nb.saved_articles import approval_summary

        return approval_summary(kwargs)
    if tool_name == APPLE_NOTES_WRITE_ACTION:
        from hearth_nb.tools.apple_notes_write import notes_write_summary

        return notes_write_summary(kwargs)
    if tool_name == "schedule_page_watch":
        from hearth_nb.watch.scheduled import scheduled_watch_summary

        return scheduled_watch_summary(kwargs)
    if tool_name in {"schedule_task", "unschedule_task"}:
        from hearth_nb.scheduled_tasks.summary import scheduled_task_approval_summary

        return scheduled_task_approval_summary(tool_name, kwargs)
    if tool_name == "send_outbound_message":
        from hearth_nb.send.flags import nb_send_enabled
        from hearth_nb.tools.outbound_send import format_tool_args_for_approval

        if nb_send_enabled():
            return f"Send outbound message:\n{format_tool_args_for_approval(kwargs)}"
    if tool_name in {"create_event", "update_event"}:
        from hearth_nb.calendar_event_registry import get_stored_calendar_event
        from hearth_nb.calendar_write import (
            CalendarWriteClarify,
            CalendarWriteValidationError,
            format_event_plain_language,
            format_update_approval,
            validate_create_request,
            validate_update_request,
        )
        from hearth_nb.reminders.runtime import default_user_timezone

        try:
            if tool_name == "create_event":
                req = validate_create_request(
                    title=str(kwargs.get("title") or ""),
                    start=str(kwargs.get("start") or ""),
                    end=str(kwargs.get("end") or ""),
                    duration_minutes=kwargs.get("duration_minutes"),
                    calendar=kwargs.get("calendar"),
                    location=kwargs.get("location"),
                    notes=kwargs.get("notes"),
                    tz_name=default_user_timezone(),
                )
                return format_event_plain_language(req, verb="schedule")
            eid, req = validate_update_request(
                event_id=str(kwargs.get("event_id") or ""),
                title=kwargs.get("title"),
                start=kwargs.get("start"),
                end=kwargs.get("end"),
                duration_minutes=kwargs.get("duration_minutes"),
                calendar=kwargs.get("calendar"),
                location=kwargs.get("location"),
                notes=kwargs.get("notes"),
                tz_name=default_user_timezone(),
            )
            stored = get_stored_calendar_event(eid)
            if stored is None:
                raise CalendarWriteValidationError(
                    "I can only move calendar events Hearth created. "
                    "I don't have that event id on file."
                )
            return format_update_approval(stored, req)
        except CalendarWriteClarify as exc:
            return exc.question
        except CalendarWriteValidationError as exc:
            return exc.user_message
    if tool_name == "apply_file_organize_plan":
        from hearth_nb.file_organize import format_organize_approval_summary
        from hearth_nb.file_organize_errors import FileOrganizeValidationError

        try:
            return format_organize_approval_summary(kwargs)
        except FileOrganizeValidationError as exc:
            return exc.user_message
    if tool_name == "run_shortcut":
        name = str(kwargs.get("name") or "").strip()
        rendered = render_shortcut_input_for_confirm(kwargs.get("input_text"))
        if name and rendered is not None:
            return f"Run {name!r} with input {rendered}? yes/no"
        if name:
            return f"Run {name!r}? yes/no"
        return "Run shortcut? yes/no"
    args_text = format_pending_tool_args(kwargs)
    if args_text:
        return f"Run {tool_name}: {args_text}"
    return f"Run {tool_name}"


def confirm_button_labels_for_tool(tool_name: str, payload: dict[str, Any]) -> tuple[str, str]:
    """Yes/No inline button labels (same arg source as the approval prompt)."""
    summary = approval_summary_for_gated_tool(tool_name, payload)
    return f"Yes — {summary}", "No — cancel"


def format_gate_approval_prompt(pending: "PendingAction") -> str:
    """Full user-visible confirm from the pending gate row (tool args only)."""
    from hearth_nb.approvals import _approval_prompt_text, _organize_binding

    replaced: str | None = None
    if pending.supersedes_action_id:
        replaced = pending.summary if pending.action_type == "run_shortcut" else None
    summary = approval_summary_for_gated_tool(pending.action_type, pending.payload)
    bound = _organize_binding(pending.action_type) or pending.action_type == APPLE_NOTES_WRITE_ACTION
    if pending.action_type == "send_outbound_message" and pending.payload.get("contact_draft_name"):
        bound = True
    return _approval_prompt_text(
        pending.impact,
        summary,
        replaced_summary=replaced,
        approval_id=pending.action_id if bound else None,
    )


def _canonical_approval_prompt_from_results(
    tool_results: Sequence["ToolResultRecord"],
) -> str | None:
    from hearth_nb.action_verify import _approval_prompt_from_tool_content

    from hearth_nb.approval_provenance import is_genuine_approval_record

    last = None
    for rec in tool_results:
        # HEA-382: status alone is substring-derived; trust only gate records.
        if is_genuine_approval_record(rec):
            last = rec
    # HEA-405: the newest genuine record owns the pending slot; never fall back to an older prompt.
    return _approval_prompt_from_tool_content(last.content) if last is not None else None


def _reply_is_confirmation_only(reply: str) -> bool:
    from hearth_nb.approvals import parse_confirmation

    body = (reply or "").strip()
    if not body:
        return False
    return parse_confirmation(body) is not None


def _summary_line_from_prompt(prompt: str) -> str:
    lines = [ln.strip() for ln in prompt.splitlines() if ln.strip()]
    if len(lines) >= 2:
        return lines[1]
    return ""


def merge_model_reply_with_approval_prompt(
    reply: str,
    tool_results: Sequence["ToolResultRecord"],
) -> str:
    """Ensure the gated-tool confirm is present; model text may follow, not replace."""
    from hearth_nb.approval_provenance import is_genuine_approval_record

    prompt = _canonical_approval_prompt_from_results(tool_results)
    if not prompt:
        return reply
    if any(
        rec.name in BROWSER_APPROVAL_TOOLS and is_genuine_approval_record(rec)
        for rec in tool_results
    ):
        return prompt
    body = (reply or "").strip()
    if not body:
        return prompt
    if prompt in body:
        idx = body.index(prompt)
        prefix = body[:idx].strip()
        suffix = body[idx + len(prompt) :].strip()
        if prefix:
            return f"{prompt}\n\n{suffix}" if suffix else prompt
        return f"{prompt}\n\n{suffix}" if suffix else prompt
    if _reply_is_confirmation_only(body):
        return prompt
    low = body.lower()
    if "need your approval" in low and "reply **yes**" in low:
        if "Reply **yes:" in prompt:
            return prompt
        summary_line = _summary_line_from_prompt(prompt)
        if summary_line and summary_line in body:
            marker = "i need your approval before i do this"
            start = low.find(marker)
            if start >= 0:
                trimmed = body[start:].strip()
                return trimmed if trimmed else prompt
        return prompt
    if "need your approval" not in low:
        return f"{prompt}\n\n{body}"
    return prompt


def telegram_outbound_is_literal_approval_confirm(text: str) -> bool:
    """True when Telegram must not parse this text as Markdown/HTML.

    Pending gate confirms and denial/fallback copies include tool args that may
    look like links or markup. They are sent with no parse mode (HEA-224).
    """
    body = text or ""
    lowered = body.lower()
    if "cancelled." in lowered and "did **not** run" in lowered:
        return True
    return (
        "i need your approval before i do this" in lowered
        or "i still need an explicit yes or no" in lowered
    )


def deliver_pending_gate_confirm(reply: str, pending: "PendingAction | None") -> str:
    """Telegram safety net: pending confirm from gate args, not model wording."""
    if pending is None:
        return reply
    stored = str(pending.payload.get("confirm_prompt") or "").strip()
    if pending.action_type in BROWSER_APPROVAL_TOOLS:
        return stored
    shortcut = pending.action_type == "run_shortcut"
    prompt = stored if shortcut else stored or format_gate_approval_prompt(pending)
    text = reply or ""
    if prompt and prompt not in text:
        body = text.strip()
        if not body or (not shortcut and _reply_is_confirmation_only(body)):
            return prompt
        return f"{prompt}\n\n{body}"
    return text
