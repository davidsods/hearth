"""Eval turns for inbound voice notes (HEA-57)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings

_REPO_ROOT = Path(__file__).resolve().parents[4]


def resolve_voice_fixture_path(voice_path: str) -> Path:
    path = Path(voice_path).expanduser()
    if not path.is_absolute():
        path = (_REPO_ROOT / path).resolve()
    return path


async def deliver_eval_voice_turn(
    settings: HearthSettings,
    voice_path: str,
) -> str:
    from hearth_nb.voice.telegram_voice import prepare_voice_turn

    path = resolve_voice_fixture_path(voice_path)
    if not path.is_file():
        raise FileNotFoundError(f"voice fixture not found: {path}")
    _, _, immediate = await prepare_voice_turn(
        settings,
        download_path=path,
        duration_sec=2,
        declared_bytes=path.stat().st_size,
    )
    return immediate or ""