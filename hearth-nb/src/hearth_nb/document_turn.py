"""Attach stored document excerpts to ordinary chat() turns (nb parity with daemon session)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.pipeline import document_turn_route
from hearth_nb.documents.prompt import DocumentView, prepare_document_view, should_attach_stored_document

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.turn_policy import TurnRoute


def document_view_for_chat_turn(
    user_text: str,
    *,
    settings: HearthSettings,
    chat_id: str,
    turn_route: TurnRoute,
) -> tuple[DocumentView | None, TurnRoute]:
    """When a thread has a stored document, render the untrusted excerpt for the model."""
    if not settings.document_qa_enabled:
        return None, turn_route
    memory = document_memory_store(settings.data_dir)
    if memory.get_thread_document(chat_id) is None:
        return None, turn_route
    if not should_attach_stored_document(user_text, just_ingested=False):
        return None, turn_route
    doc_view = prepare_document_view(
        memory,
        chat_id,
        user_text,
        num_ctx=settings.ollama_num_ctx,
        just_ingested=False,
    )
    if doc_view is None:
        return None, turn_route
    return doc_view, document_turn_route(turn_route, user_text)