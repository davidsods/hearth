"""Download-agnostic ingest: validate, extract, store one copy, delete the temp file."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from hearth_nb.documents.extract import extract_local_document, safe_display_name
from hearth_nb.documents.files import dispose_download, safe_file_key
from hearth_nb.documents.limits import DOCUMENT_EXTRACT_TIMEOUT_SEC_DEFAULT, user_message_for_reason
from hearth_nb.documents.prompt import user_asked_to_keep
from hearth_nb.documents.types import ExtractResult, InboundDocument, IngestOutcome

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.document_memory import DocumentMemoryStore

logger = logging.getLogger(__name__)


def _failure(reason: str, filename: str, *, max_bytes: int, error_type: str = "") -> ExtractResult:
    return ExtractResult(
        ok=False,
        kind="",
        filename=filename,
        segments=(),
        chars_total=0,
        pages_total=0,
        reason=reason,
        user_message=user_message_for_reason(reason, max_bytes=max_bytes),
        error_type=error_type,
    )


def _keep_fillable_pdf(
    settings: HearthSettings, chat_id: str, document: InboundDocument, result: ExtractResult
) -> None:
    """HEA-236: remember a fillable PDF for "fill this out"; a newer upload replaces it."""
    from hearth_nb.flags import flag_env_value

    if not flag_env_value("HEARTH_NB_PDF_FORMS_ENABLED"):
        return
    from hearth_nb.documents.pdf_form_store import forget_form, retain_form_if_fillable

    try:
        if result.kind == "pdf" and document.path is not None and document.path.is_file():
            retain_form_if_fillable(settings.data_dir, chat_id, document.path, result.filename)
        else:
            forget_form(settings.data_dir, chat_id)
    except Exception as exc:  # never fail an upload because the form copy failed
        logger.warning("PDF form retain failed error_type=%s", type(exc).__name__)


async def ingest_inbound_document(
    settings: HearthSettings,
    memory: DocumentMemoryStore,
    chat_id: str,
    caption: str,
    document: InboundDocument,
    *,
    local_source: Path | None = None,
) -> IngestOutcome:
    """Extract one local file into the thread. Idempotent per chat (one stored copy)."""
    filename = safe_display_name(document.filename)
    file_key = safe_file_key(document.file_key)
    max_bytes = settings.document_max_bytes if settings.document_max_bytes > 0 else 1
    max_pages = settings.document_max_pages if settings.document_max_pages > 0 else 1
    max_chars = (
        settings.document_max_stored_chars if settings.document_max_stored_chars > 0 else 1
    )
    timeout = settings.document_extract_timeout_sec
    if timeout <= 0:
        timeout = DOCUMENT_EXTRACT_TIMEOUT_SEC_DEFAULT

    byte_count = document.declared_bytes if document.declared_bytes is not None else -1
    if document.path is not None and document.path.is_file():
        try:
            byte_count = document.path.stat().st_size
        except OSError:
            byte_count = -1

    result: ExtractResult
    if document.preset_reason:
        result = _failure(document.preset_reason, filename, max_bytes=max_bytes)
    else:
        try:
            loop = asyncio.get_running_loop()
            result = await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    lambda: extract_local_document(
                        document.path,
                        filename=document.filename,
                        mime_type=document.mime_type,
                        declared_bytes=document.declared_bytes,
                        max_bytes=max_bytes,
                        max_pages=max_pages,
                        max_stored_chars=max_chars,
                    ),
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            result = _failure("timeout", filename, max_bytes=max_bytes, error_type="TimeoutError")
        except Exception as exc:
            result = _failure(
                "corrupt", filename, max_bytes=max_bytes, error_type=type(exc).__name__
            )

    stored = False
    if result.ok:
        segments = list(result.segments)
        chars_total = result.chars_total
        table_payload: dict[str, object] | None = None
        if (
            settings.sheets_enabled
            and document.path is not None
            and result.kind in {"csv", "xlsx"}
        ):
            from hearth_nb.documents.sheets import (
                SpreadsheetStoreError,
                build_spreadsheet_handle_summary,
                parse_tabular_file,
                table_to_payload,
                validate_table_for_storage,
            )
            from hearth_nb.documents.sheets_flag import sheets_enabled_from_env

            if sheets_enabled_from_env():
                parsed = parse_tabular_file(
                    document.path,
                    filename=result.filename,
                    mime_type=document.mime_type,
                    max_bytes=max_bytes,
                )
                if not parsed.ok or parsed.table is None:
                    result = ExtractResult(
                        ok=False,
                        kind=result.kind,
                        filename=result.filename,
                        segments=(),
                        chars_total=0,
                        pages_total=result.pages_total,
                        reason=parsed.reason or "corrupt",
                        user_message=parsed.user_message
                        or user_message_for_reason(
                            parsed.reason or "corrupt", max_bytes=max_bytes
                        ),
                        error_type="",
                    )
                else:
                    try:
                        validate_table_for_storage(parsed.table)
                    except SpreadsheetStoreError as exc:
                        result = ExtractResult(
                            ok=False,
                            kind=result.kind,
                            filename=result.filename,
                            segments=(),
                            chars_total=0,
                            pages_total=result.pages_total,
                            reason="sheet_grid_oversize",
                            user_message=exc.user_message,
                            error_type="SpreadsheetStoreError",
                        )
                    else:
                        handle_text = build_spreadsheet_handle_summary(
                            filename=result.filename,
                            table=parsed.table,
                        )
                        segments = [handle_text]
                        chars_total = len(handle_text)
                        table_payload = table_to_payload(parsed.table)
        if result.ok:
            try:
                memory.upsert_thread_document(
                    chat_id,
                    file_key=file_key,
                    filename=result.filename,
                    kind=result.kind,
                    segments=segments,
                    chars_total=chars_total,
                    pages_total=result.pages_total or len(segments),
                    table_payload=table_payload,
                    local_source=local_source,
                )
                stored = True
            except SpreadsheetStoreError as exc:
                logger.warning(
                    "Document store failed reason=spreadsheet_oversize error_type=SpreadsheetStoreError"
                )
                failed = _failure(
                    "sheet_grid_oversize",
                    filename,
                    max_bytes=max_bytes,
                    error_type="SpreadsheetStoreError",
                )
                result = ExtractResult(
                    ok=False,
                    kind=result.kind,
                    filename=result.filename,
                    segments=(),
                    chars_total=0,
                    pages_total=result.pages_total,
                    reason=failed.reason,
                    user_message=exc.user_message,
                    error_type=failed.error_type,
                )
            except Exception as exc:
                logger.warning(
                    "Document store failed reason=store_error error_type=%s",
                    type(exc).__name__,
                )
                result = _failure(
                    "corrupt", filename, max_bytes=max_bytes, error_type=type(exc).__name__
                )

    if stored:
        _keep_fillable_pdf(settings, chat_id, document, result)
    kept = dispose_download(
        document.path,
        keep=stored and user_asked_to_keep(caption),
        data_dir=settings.data_dir,
        file_key=file_key,
        filename=result.filename or filename,
    )
    logger.info(
        "Document extract reason=%s kind=%s bytes=%s pages=%s segments=%s kept=%s error_type=%s",
        result.reason,
        result.kind or "-",
        byte_count,
        result.pages_total,
        len(result.segments),
        kept,
        result.error_type or "-",
    )
    return IngestOutcome(
        ok=stored,
        user_message="" if stored else result.user_message,
        reason=result.reason,
        kept=kept,
        filename=result.filename or filename,
    )