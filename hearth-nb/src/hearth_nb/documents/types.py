"""Inbound document types (``hearth_daemon.documents.types``)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class InboundDocument:
    filename: str
    file_key: str
    path: Path | None = None
    mime_type: str | None = None
    declared_bytes: int | None = None
    preset_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ExtractResult:
    ok: bool
    kind: str
    filename: str
    segments: tuple[str, ...]
    chars_total: int
    pages_total: int
    reason: str
    user_message: str
    error_type: str = ""


@dataclass(frozen=True, slots=True)
class StoredDocument:
    chat_id: str
    file_key: str
    filename: str
    kind: str
    segments: tuple[str, ...]
    chars_total: int
    pages_total: int
    last_segment_start: int
    last_segment_end: int
    table: object | None = None


@dataclass(frozen=True, slots=True)
class IngestOutcome:
    ok: bool
    user_message: str
    reason: str
    kept: bool
    filename: str