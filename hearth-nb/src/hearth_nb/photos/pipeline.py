"""Inbound Telegram photo OCR and model-backed Q&A."""

from __future__ import annotations

import logging
import os
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from hearth_nb.documents.pipeline import document_turn_route
from hearth_nb.photos import photo_ocr_persist_enabled, photos_enabled
from hearth_nb.photos.limits import (
    NO_TEXT_REPLY,
    OCR_FAILED_REPLY,
    OCR_SETUP_REPLY,
    PHOTO_UNSUPPORTED_IMAGE_REPLY,
    max_ocr_text_chars,
    max_photo_bytes,
    oversize_photo_reply,
)
from hearth_nb.photos.ocr import PhotoOcrBackend, resolve_photo_ocr_backend
from hearth_nb.photos.ollama_vision import transcribe_local_photo
from hearth_nb.photos.probe import image_probe_reject_reason
from hearth_nb.photos.prompt import (
    excerpt_from_rendered_image_text,
    render_image_text_message,
    user_messages_for_image_turn,
)
from hearth_nb.photos.telegram_photo import PhotoCaption, _UNAVAILABLE, store_save_photo
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.turn_policy import route_turn

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.approvals import ApprovalGate

logger = logging.getLogger(__name__)

_PHOTO_TURN_FAILURE = "Sorry, I could not process that image."


async def prepare_photo_turn(
    settings: HearthSettings,
    *,
    download_path: Path,
    declared_bytes: int | None,
    ocr_backend: PhotoOcrBackend | None = None,
) -> tuple[str | None, str | None]:
    """Return ``(image_text_block, immediate_reply)``; block is None when immediate is set."""
    if not photos_enabled():
        return None, None
    limit = max_photo_bytes()
    size = declared_bytes
    if download_path.is_file():
        size = download_path.stat().st_size
    if size is not None and size > limit:
        return None, oversize_photo_reply(limit)
    dimension_reply = image_probe_reject_reason(download_path)
    if dimension_reply is not None:
        return None, dimension_reply
    try:
        from PIL import Image
    except ImportError:
        return None, PHOTO_UNSUPPORTED_IMAGE_REPLY
    try:
        with download_path.open("rb") as photo:
            image = photo.read(limit + 1)
        if len(image) > limit:
            return None, oversize_photo_reply(limit)
        with Image.open(BytesIO(image), formats=("JPEG", "PNG")) as photo:
            photo.load()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None, PHOTO_UNSUPPORTED_IMAGE_REPLY

    native_text = await transcribe_local_photo(settings, image)
    cleaned = sanitize_document_text(native_text or "").strip()
    if not cleaned:
        fallback_disabled = os.getenv("HEARTH_NB_PHOTO_APPLE_VISION_DISABLED") == "1"
        engine = None if fallback_disabled else ocr_backend or resolve_photo_ocr_backend()
        if engine is None:
            return None, NO_TEXT_REPLY if native_text is not None else OCR_SETUP_REPLY
        try:
            result = await engine.recognize_image(download_path)
        except Exception:
            logger.warning("photo ocr backend failed")
            return None, OCR_FAILED_REPLY
        cleaned = sanitize_document_text(result.text).strip()
    cleaned = cleaned[:max_ocr_text_chars()]
    if not cleaned:
        return None, NO_TEXT_REPLY
    block = render_image_text_message(excerpt=cleaned)
    return block, None


def _store_latest_photo(
    settings: HearthSettings,
    chat_id: str,
    *,
    telegram_message_id: str | None,
    image_block: str,
) -> None:
    if not photo_ocr_persist_enabled():
        return
    msg_id = (telegram_message_id or "").strip()
    if not msg_id:
        return
    from hearth_nb.document_memory import document_memory_store

    document_memory_store(settings.data_dir).upsert_thread_photo(
        chat_id,
        telegram_message_id=msg_id,
        image_block=image_block,
    )


async def deliver_inbound_photo_turn(
    settings: HearthSettings,
    chat_id: str,
    caption: str | PhotoCaption,
    *,
    download_path: Path,
    declared_bytes: int | None,
    approval_gate: ApprovalGate | None = None,
    ocr_backend: PhotoOcrBackend | None = None,
    telegram_message_id: str | None = None,
) -> str:
    if not photos_enabled():
        return ""
    from hearth_nb.photos.save import photo_save_enabled

    caption, sender = caption if isinstance(caption, PhotoCaption) else (caption, None)
    msg_id = (telegram_message_id or "").strip() or None
    if msg_id:
        from hearth_nb.photos.prompt import render_current_photo_unavailable

        _store_latest_photo(
            settings,
            chat_id,
            telegram_message_id=msg_id,
            image_block=render_current_photo_unavailable(telegram_message_id=msg_id),
        )
    block, immediate = await prepare_photo_turn(
        settings,
        download_path=download_path,
        declared_bytes=declared_bytes,
        ocr_backend=ocr_backend,
    )
    if sender and msg_id and photo_save_enabled():
        store_save_photo(settings.data_dir, chat_id, sender, msg_id, block or _UNAVAILABLE)
    from hearth_nb import receipt_vault

    held = receipt_vault.hold(settings.data_dir, chat_id, download_path, excerpt_from_rendered_image_text(block) if block else "")
    if immediate is not None:
        return immediate
    if (reply := receipt_vault.caption_reply(caption, held, chat_id)) is not None:
        return reply
    if not block:
        return _PHOTO_TURN_FAILURE
    block = render_image_text_message(
        excerpt=excerpt_from_rendered_image_text(block),
        telegram_message_id=msg_id,
        scope="current",
    )
    _store_latest_photo(
        settings,
        chat_id,
        telegram_message_id=msg_id,
        image_block=block,
    )
    user_text = (caption or "").strip() or "What does this say?"
    from hearth_nb.app import chat

    base_route = route_turn(user_text)
    turn_route = document_turn_route(base_route, user_text)
    task_message = user_messages_for_image_turn(image_block=block, user_text=user_text)[1]
    from hearth_nb.send_turn import media_caption_turn

    try:
        with media_caption_turn():
            return await chat(
                user_text,
                settings=replace(settings, tracing_enabled=False),
                uploaded_file_context=block,
                model_user_text=task_message,
                turn_route=turn_route,
                chat_id=chat_id,
                trace_channel="telegram",
                approval_gate=approval_gate,
                source_message_id=msg_id,
            )
    except Exception:
        logger.warning("photo chat failed")
        return _PHOTO_TURN_FAILURE