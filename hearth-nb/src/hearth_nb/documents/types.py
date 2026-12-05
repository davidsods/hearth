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