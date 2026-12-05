"""Inbound document ingest, extract, and model-backed Q&A for hearth-nb Telegram."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.ingest import ingest_inbound_document
from hearth_nb.documents.limits import COULD_NOT_READ, user_message_for_reason
from hearth_nb.documents.prompt import compose_document_reply, prepare_document_view
from hearth_nb.documents.types import InboundDocument
from hearth_nb.turn_policy import TurnRoute, route_turn

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings

logger = logging.getLogger(__name__)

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


def _document_route(route: TurnRoute) -> TurnRoute:
    return TurnRoute(
        tool_profile="none",
        omit_model_history=route.omit_model_history,
        tool_allowlist=None,
        turn_intent=route.turn_intent,
    )


async def deliver_inbound_document_turn(
    settings: HearthSettings,
    chat_id: str,
    caption: str,
    document: InboundDocument,
) -> str:
    """Extract text from a validated local file and answer from the excerpt."""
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

    from hearth_nb.app import chat

    memory = document_memory_store(settings.data_dir)
    ingested = await ingest_inbound_document(
        settings, memory, chat_id, caption, document
    )
    if not ingested.ok:
        return ingested.user_message

    user_text = (caption or "").strip() or "What does this document say?"
    doc_view = prepare_document_view(
        memory,
        chat_id,
        user_text,
        num_ctx=settings.ollama_num_ctx,
        just_ingested=True,
    )
    if doc_view is None:
        return COULD_NOT_READ

    base_route = route_turn(user_text)
    turn_route = _document_route(base_route)
    logger.info(
        "Document answer temperature=%.1f window=%d-%d",
        0.2,
        doc_view.start_segment,
        doc_view.end_segment,
    )
    model_reply = await chat(
        user_text,
        settings=settings,
        model_user_text=doc_view.model_text,
        turn_route=turn_route,
        chat_id=chat_id,
        trace_channel="telegram",
    )
    return compose_document_reply(
        filename=doc_view.filename,
        part_label_text=doc_view.part_label,
        model_reply=model_reply,
        kept=ingested.kept,
        at_end=doc_view.at_end,
    )