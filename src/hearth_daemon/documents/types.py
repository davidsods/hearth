"""Types for local document ingest. No file bytes and no extracted text in logs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class InboundDocument:
    """A file already on this machine, or a rejection decided before download."""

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


@dataclass(frozen=True, slots=True)
class IngestOutcome:
    ok: bool
    user_message: str
    reason: str
    kept: bool
    filename: str
