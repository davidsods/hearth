"""Attach stored document excerpts to ordinary chat() turns (nb parity with daemon session)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.prompt import DocumentView, prepare_document_view, should_attach_stored_document

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.turn_policy import TurnRoute


def _document_view_legacy_followup(
    user_text: str,
    *,
    settings: HearthSettings,
    chat_id: str,
    memory: object,
    stored_segments: tuple[str, ...],
) -> DocumentView | None:
    """Main-path follow-up attach (flag off): gate once, then build the view."""
    if not should_attach_stored_document(
        user_text,
        just_ingested=False,
        stored_segments=stored_segments,
    ):
        return None
    return prepare_document_view(
        memory,  # type: ignore[arg-type]
        chat_id,
        user_text,
        num_ctx=settings.ollama_num_ctx,
        just_ingested=False,
    )


def _document_view_followup_enabled(
    user_text: str,
    *,
    settings: HearthSettings,
    chat_id: str,
    memory: object,
    stored_segments: tuple[str, ...],
) -> DocumentView | None:
    """HEA-170: single attach gate; prepare_document_view must not re-drop follow-ups."""
    if not should_attach_stored_document(
        user_text,
        just_ingested=False,
        stored_segments=stored_segments,
        doc_followup_enabled=True,
    ):
        return None
    return prepare_document_view(
        memory,  # type: ignore[arg-type]
        chat_id,
        user_text,
        num_ctx=settings.ollama_num_ctx,
        just_ingested=False,
        attach_already_verified=True,
        doc_followup_enabled=True,
        max_stored_chars=settings.document_max_stored_chars,
    )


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
    stored = memory.get_thread_document(chat_id)
    if stored is None:
        return None, turn_route
    if settings.nb_doc_followup_enabled:
        doc_view = _document_view_followup_enabled(
            user_text,
            settings=settings,
            chat_id=chat_id,
            memory=memory,
            stored_segments=stored.segments,
        )
    else:
        doc_view = _document_view_legacy_followup(
            user_text,
            settings=settings,
            chat_id=chat_id,
            memory=memory,
            stored_segments=stored.segments,
        )
    if doc_view is None:
        return None, turn_route
    return doc_view, turn_route
