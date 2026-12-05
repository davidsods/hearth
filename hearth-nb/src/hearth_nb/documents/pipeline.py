"""Document turn seam — extract/answer port is a follow-on P3 ticket.

Telegram downloads and applies allowlist + size checks here; preset rejections
return the same user-facing text as ``hearth_daemon.documents.ingest``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from hearth_nb.documents.limits import user_message_for_reason
from hearth_nb.documents.types import InboundDocument

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings

logger = logging.getLogger(__name__)


def immediate_document_reply(settings: HearthSettings, document: InboundDocument) -> str | None:
    """Return a final reply when ingest should not run (oversize, unsupported, …)."""
    if not document.preset_reason:
        return None
    return user_message_for_reason(
        document.preset_reason,
        max_bytes=settings.document_max_bytes,
    )


async def deliver_inbound_document_turn(
    settings: HearthSettings,
    chat_id: str,
    caption: str,
    document: InboundDocument,
) -> str:
    """Hand off a validated local file to the document pipeline (not ported yet)."""
    preset = immediate_document_reply(settings, document)
    if preset is not None:
        return preset
    del chat_id, caption
    logger.info(
        "document pipeline seam kind=telegram file_key=%s bytes_declared=%s",
        document.file_key,
        document.declared_bytes if document.declared_bytes is not None else -1,
    )
    return (
        "I received your file, but full document Q&A in hearth-nb is not wired yet "
        "(document pipeline ticket). Try the legacy daemon path for PDF questions."
    )