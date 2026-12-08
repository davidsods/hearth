"""Mac OCR eval turns for ``evals/hea87-photos.yaml`` (metadata ``photo_path``)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from hearth_nb.photos.pipeline import deliver_inbound_photo_turn

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.approvals import ApprovalGate
    from hearth_nb.photos.ocr import PhotoOcrBackend

_REPO_ROOT = Path(__file__).resolve().parents[4]


def resolve_photo_fixture_path(photo_path: str) -> Path:
    path = Path(photo_path).expanduser()
    if not path.is_absolute():
        path = (_REPO_ROOT / path).resolve()
    return path


async def deliver_eval_photo_turn(
    settings: HearthSettings,
    chat_id: str,
    caption: str,
    photo_path: str,
    *,
    approval_gate: ApprovalGate | None = None,
    ocr_backend: PhotoOcrBackend | None = None,
) -> str:
    path = resolve_photo_fixture_path(photo_path)
    if not path.is_file():
        raise FileNotFoundError(f"photo fixture not found: {path}")
    return await deliver_inbound_photo_turn(
        settings,
        chat_id,
        caption,
        download_path=path,
        declared_bytes=path.stat().st_size,
        approval_gate=approval_gate,
        ocr_backend=ocr_backend,
    )