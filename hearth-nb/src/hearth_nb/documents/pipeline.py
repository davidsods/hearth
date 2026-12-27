"""Inbound document ingest, extract, and model-backed Q&A for hearth-nb Telegram."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.ingest import ingest_inbound_document
from hearth_nb.documents.limits import COULD_NOT_READ, user_message_for_reason
from hearth_nb.documents.prompt import (
    compose_document_reply,
    prepare_document_view,
    prepare_uploaded_file_context_message,
    should_attach_stored_document,
    user_message_needs_uploaded_file_context,
    user_message_requests_non_document_action,
)
from hearth_nb.documents.sheets import (
    filtered_count_relevant_to_table,
    try_parse_before_ingest,
    user_message_requests_sheet_aggregate,
)
from hearth_nb.documents.types import InboundDocument
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.tool_prepare import SAVE_PREFERENCE_TOOL_NAME
from hearth_nb.turn_policy import (
    TurnRoute,
    route_turn,
    user_message_requests_preference_save,
    user_message_requests_web_research,
)
from hearth_nb.documents.prompt import user_message_is_web_plus_document_caption

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.approvals import ApprovalGate

logger = logging.getLogger(__name__)

_DOCUMENT_TURN_FAILURE = "Sorry, I could not process that document."
_DOCUMENT_QA_STUB = (
    "I received your file, but full document Q&A in hearth-nb is not wired yet "
    "(document pipeline ticket). Try the legacy daemon path for PDF questions."
)


def immediate_document_reply(settings: HearthSettings, document: InboundDocument) -> str | None:
    """Return a final reply when ingest should not run (oversize, unsupported, …)."""
    if not document.preset_reason:
        return None
    return user_message_for_reason(
        document.preset_reason,
        max_bytes=settings.document_max_bytes,
    )


_DOCUMENT_TEXT_TOOLS = frozenset({SAVE_PREFERENCE_TOOL_NAME})


def spreadsheet_document_tool_route(
    settings: HearthSettings,
    chat_id: str,
    user_text: str,
    route: TurnRoute,
) -> TurnRoute | None:
    """Offer query_spreadsheet when a tabular file is stored and the user wants aggregates."""
    if not settings.sheets_enabled or not settings.document_qa_enabled:
        return None
    from hearth_nb.documents.sheets_flag import sheets_enabled_from_env
    from hearth_nb.tools.sheets_tool import QUERY_SPREADSHEET_TOOL_NAME

    if not sheets_enabled_from_env():
        return None
    if not user_message_requests_sheet_aggregate(user_text):
        return None
    from hearth_nb.document_memory import document_memory_store
    from hearth_nb.documents.sheets import TableData, is_tabular_document_kind

    stored = document_memory_store(settings.data_dir).get_thread_document(chat_id)
    if stored is None or not is_tabular_document_kind(stored.kind):
        return None
    table = getattr(stored, "table", None)
    if not isinstance(table, TableData) or not filtered_count_relevant_to_table(user_text, table):
        return None
    return TurnRoute(
        tool_profile="no_web",
        omit_model_history=route.omit_model_history,
        tool_allowlist=frozenset({QUERY_SPREADSHEET_TOOL_NAME}),
        turn_intent=route.turn_intent,
    )


def document_text_tool_route(route: TurnRoute, user_text: str) -> TurnRoute:
    """File context with tools only on explicit remember-intent turns (no web+doc tools)."""
    lowered = user_text or ""
    if user_message_is_web_plus_document_caption(lowered):
        return document_turn_route(route, user_text)
    if not user_message_requests_preference_save(lowered):
        return document_turn_route(route, user_text)
    return TurnRoute(
        tool_profile="no_web",
        omit_model_history=route.omit_model_history,
        tool_allowlist=_DOCUMENT_TEXT_TOOLS,
        turn_intent=route.turn_intent,
    )


def document_turn_route(route: TurnRoute, user_text: str) -> TurnRoute:
    del user_text
    return TurnRoute(
        tool_profile="none",
        omit_model_history=route.omit_model_history,
        tool_allowlist=None,
        turn_intent=route.turn_intent,
    )


def _tool_pool_needs_approval_gate(settings: HearthSettings) -> bool:
    from hearth_nb.skills import loader as skill_loader

    if skill_loader.skills_enabled_from_env():
        return True
    return bool(build_hearth_tool_pool(settings))


def _resolve_document_approval_gate(
    settings: HearthSettings,
    approval_gate: ApprovalGate | None,
) -> ApprovalGate | None:
    gate = approval_gate
    if gate is None and _tool_pool_needs_approval_gate(settings):
        gate = approval_gate_for(settings)
    if _tool_pool_needs_approval_gate(settings) and gate is None:
        logger.error("document turn missing approval_gate for tool pool")
        return None
    return gate


async def deliver_inbound_document_turn(
    settings: HearthSettings,
    chat_id: str,
    caption: str,
    document: InboundDocument,
    *,
    approval_gate: ApprovalGate | None = None,
) -> str:
    """Extract text from a validated local file and answer from the excerpt."""
    from hearth_nb.send_turn import media_caption_turn

    with media_caption_turn():
        return await _deliver_inbound_document_turn(
            settings, chat_id, caption, document, approval_gate=approval_gate
        )


async def _deliver_inbound_document_turn(
    settings: HearthSettings,
    chat_id: str,
    caption: str,
    document: InboundDocument,
    *,
    approval_gate: ApprovalGate | None = None,
) -> str:
    preset = immediate_document_reply(settings, document)
    if preset is not None:
        return preset
    if not settings.document_qa_enabled:
        logger.info(
            "document pipeline disabled file_key=%s bytes_declared=%s",
            document.file_key,
            document.declared_bytes if document.declared_bytes is not None else -1,
        )
        return _DOCUMENT_QA_STUB

    from hearth_nb import receipt_vault
    from hearth_nb.app import chat

    held = await asyncio.to_thread(receipt_vault.hold_document, settings, chat_id, document.path, document.filename)
    if (reply := receipt_vault.caption_reply(caption, held, chat_id)) is not None:
        return reply
    tabular = try_parse_before_ingest(
        document,
        max_bytes=settings.document_max_bytes,
    )
    memory = document_memory_store(settings.data_dir)
    ingested = await ingest_inbound_document(
        settings, memory, chat_id, caption, document
    )
    if not ingested.ok:
        return ingested.user_message

    if (
        tabular is not None
        and not tabular.ok
        and user_message_requests_sheet_aggregate(caption)
        and tabular.user_message
    ):
        return tabular.user_message

    user_text = (caption or "").strip() or "What does this document say?"
    doc_view = prepare_document_view(
        memory,
        chat_id,
        user_text,
        num_ctx=settings.ollama_num_ctx,
        just_ingested=True,
        doc_followup_enabled=settings.nb_doc_followup_enabled,
    )
    if doc_view is None:
        if should_attach_stored_document(user_text, just_ingested=True):
            return COULD_NOT_READ
        gate = _resolve_document_approval_gate(settings, approval_gate)
        if gate is None and _tool_pool_needs_approval_gate(settings):
            return _DOCUMENT_TURN_FAILURE
        file_context = None
        if user_message_needs_uploaded_file_context(user_text, just_ingested=True):
            file_context = prepare_uploaded_file_context_message(
                memory,
                chat_id,
                user_text,
                num_ctx=settings.ollama_num_ctx,
            )
        try:
            base = route_turn(user_text)
            if user_message_requests_non_document_action(user_text):
                routed = document_text_tool_route(base, user_text) if file_context else base
            else:
                routed = (
                    document_text_tool_route(base, user_text)
                    if file_context
                    else document_turn_route(base, user_text)
                )
            return await chat(
                user_text,
                settings=settings,
                turn_route=routed,
                chat_id=chat_id,
                trace_channel="telegram",
                approval_gate=gate,
                uploaded_file_context=file_context,
            )
        except ValueError as exc:
            if "approval_gate" in str(exc):
                logger.error("document caption chat rejected missing approval_gate: %s", exc)
                return _DOCUMENT_TURN_FAILURE
            raise
        except Exception:
            logger.exception("document caption chat failed")
            return _DOCUMENT_TURN_FAILURE

    base_route = route_turn(user_text)
    turn_route = spreadsheet_document_tool_route(
        settings, chat_id, user_text, base_route
    ) or document_turn_route(base_route, user_text)
    logger.info(
        "Document answer temperature=%.1f window=%d-%d",
        0.2,
        doc_view.start_segment,
        doc_view.end_segment,
    )
    gate = _resolve_document_approval_gate(settings, approval_gate)
    if gate is None and _tool_pool_needs_approval_gate(settings):
        return _DOCUMENT_TURN_FAILURE
    try:
        model_reply = await chat(
            user_text,
            settings=settings,
            inbound_document_view=doc_view,
            turn_route=turn_route,
            chat_id=chat_id,
            trace_channel="telegram",
            approval_gate=gate,
        )
    except ValueError as exc:
        if "approval_gate" in str(exc):
            logger.error("document chat rejected missing approval_gate: %s", exc)
            return _DOCUMENT_TURN_FAILURE
        raise
    except Exception:
        logger.exception("document chat failed")
        return _DOCUMENT_TURN_FAILURE
    return compose_document_reply(
        filename=doc_view.filename,
        part_label_text=doc_view.part_label,
        model_reply=model_reply,
        kept=ingested.kept,
        at_end=doc_view.at_end,
        read_was_partial=doc_view.read_was_partial,
    )