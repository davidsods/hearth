"""On-device OCR behind a small interface (tests inject a fake backend)."""

from __future__ import annotations

import asyncio
import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)


class OcrError(Exception):
    """OCR backend failed; callers must not invent text."""


@dataclass(frozen=True)
class OcrResult:
    text: str


class PhotoOcrBackend(Protocol):
    async def recognize_image(self, path: Path) -> OcrResult: ...


@dataclass
class OcrMacBackend:
    """MIT ocrmac wrapper over Apple Vision (macOS only)."""

    async def recognize_image(self, path: Path) -> OcrResult:
        return await asyncio.to_thread(self._recognize_sync, path)

    def _recognize_sync(self, path: Path) -> OcrResult:
        try:
            from ocrmac import ocrmac
        except ImportError as exc:
            raise OcrError("ocrmac is not installed") from exc
        annotations = ocrmac.OCR(str(path)).recognize()
        parts: list[str] = []
        for item in annotations or []:
            if isinstance(item, (list, tuple)) and item:
                text = str(item[0]).strip()
            elif isinstance(item, str):
                text = item.strip()
            else:
                continue
            if text:
                parts.append(text)
        return OcrResult(text="\n".join(parts).strip())


def _is_macos() -> bool:
    return sys.platform == "darwin"


def resolve_photo_ocr_backend() -> PhotoOcrBackend | None:
    if not _is_macos():
        return None
    try:
        import ocrmac  # noqa: F401
    except ImportError:
        return None
    return OcrMacBackend()