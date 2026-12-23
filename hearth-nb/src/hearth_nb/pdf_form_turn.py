"""Fixed code path for "fill out this PDF form", flag-gated (HEA-236).

Uses the PDF the person last uploaded to this chat. Code picks every value from saved
preferences; the model never sees or writes the form. Saves a filled copy, shows every
field for review, and never signs or submits.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hearth_nb.action_verify import classify_tool_result
from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.files import safe_file_key
from hearth_nb.documents.pdf_form import (
    FormField,
    PdfFormError,
    fill_pdf_copy,
    plan_fill,
    read_form_fields,
    summarize,
)
from hearth_nb.documents.pdf_form_store import load_form
from hearth_nb.file_delivery import send_telegram_file
from hearth_nb.flags import flag_env_value

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings

logger = logging.getLogger(__name__)

FLAG = "HEARTH_NB_PDF_FORMS_ENABLED"
TOOL_NAME = "fill_pdf_form"
FAILED = "I couldn't fill that form, so no new file was created."

_LEAD = r"^\s*(?:(?:hey|ok|please|pls|can you|could you|will you|would you)[\s,]+)*"
_REQUEST = re.compile(
    _LEAD + r"(?:fill|complete)\s+(?:(?:out|in)\s+)?(?:this|the|that|my)\s+(?:[\w'-]+\s+){0,4}?"
    r"(?:form|pdf|paperwork|application)\b",
    re.IGNORECASE,
)


def wants_pdf_form_fill(text: str) -> bool:
    return bool(_REQUEST.match((text or "").strip()))


def _given_for_this_form(text: str, fields: list[FormField]) -> dict[str, str]:
    """Sensitive values the person typed in this message, as "<field name> is/:/= value"."""
    given: dict[str, str] = {}
    for item in fields:
        if not item.sensitive:
            continue
        match = re.search(
            re.escape(item.name) + r"\s*(?:is|:|=)\s*([^\s,;]+)", text, re.IGNORECASE
        )
        if match:
            given[item.name] = match.group(1)
    return given


def _new_copy_path(folder: Path, stem: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    for n in range(1, 100):
        suffix = "-filled" if n == 1 else f"-filled-{n}"
        candidate = folder / f"{stem}{suffix}.pdf"
        if not candidate.exists():
            return candidate
    raise PdfFormError("Too many filled copies; please clear some first.")


async def try_fill_pdf_form_turn(
    user_text: str,
    *,
    settings: HearthSettings,
    chat_id: str,
    state: Any,
    tracing_hook: Any,
    channel: str = "hearth-nb",
) -> str | None:
    """Return the final reply, or None when this is not a fill-the-uploaded-form turn."""
    if not flag_env_value(FLAG) or not wants_pdf_form_fill(user_text):
        return None
    form = load_form(Path(settings.data_dir), chat_id)
    if form is None:
        return None
    source, filename = form
    try:
        fields = read_form_fields(source)
        details = {
            fact.key: fact.value
            for fact in document_memory_store(settings.data_dir).list_preferences()
        }
        plan = plan_fill(fields, details, given_for_this_form=_given_for_this_form(user_text, fields))
        if not plan.filled:
            return _finish(
                state, tracing_hook,
                "I don't have saved details that match this form's fields, so I filled nothing.\n"
                + summarize(plan),
                ok=False,
            )
        folder = Path(settings.data_dir) / "files" / safe_file_key(chat_id)
        dest = _new_copy_path(folder, Path(filename).stem[:60] or "form")
        fill_pdf_copy(source, dest, plan)
    except PdfFormError as exc:
        return _finish(state, tracing_hook, f"{FAILED} {exc}", ok=False)
    except Exception as exc:
        logger.warning("fill_pdf_form failed error_type=%s", type(exc).__name__)
        return _finish(state, tracing_hook, FAILED, ok=False)
    review = summarize(plan)
    if channel == "telegram" and await send_telegram_file(chat_id, dest):
        return _finish(state, tracing_hook, f"{review}\nSent {dest.name}.", ok=True)
    return _finish(state, tracing_hook, f"{review}\nSaved {dest.name} in {dest.parent}.", ok=True)


def _finish(state: Any, tracing_hook: Any, reply: str, *, ok: bool) -> str:
    state.tool_results.append(
        classify_tool_result(TOOL_NAME, reply, outcome="success" if ok else "error", source="deterministic_pdf_form")
    )
    tracing_hook.record_deterministic_tool(TOOL_NAME, result="ok" if ok else "error")
    return reply
