"""Eval turns for inbound voice notes (HEA-57)."""

from __future__ import annotations

import wave
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings

_REPO_ROOT = Path(__file__).resolve().parents[4]


def resolve_voice_fixture_path(voice_path: str) -> Path:
    path = Path(voice_path).expanduser()
    if not path.is_absolute():
        path = (_REPO_ROOT / path).resolve()
    return path


def _eval_afconvert_safety(case: str) -> str:
    from hearth_nb.voice.transcribe import AFCONVERT_PATH, VoiceConversionFailed, convert_to_whisper_wav
    from hearth_nb_dev.eval.voice_fixture import run_synthetic_audio_tool, write_synthetic_wav

    with TemporaryDirectory(prefix="hearth-voice-eval-") as directory:
        source = Path(directory) / "note.m4a"
        if case == "remote":
            source = Path("https://example.invalid/note.m4a")
        elif case == "unsupported":
            source.write_bytes(b"#EXTM3U\nhttps://example.invalid/audio.m4a\n")
        elif case in {"valid", "oversized", "overlong"}:
            write_synthetic_wav(source, seconds=121 if case == "overlong" else 1)
            if case == "oversized":
                with source.open("r+b") as audio:
                    audio.truncate(20 * 1024 * 1024 + 1)
        else:
            raise ValueError(f"unknown afconvert eval input: {case}")
        for local_only in (False, True):
            with (
                patch("hearth_nb.voice.transcribe.afconvert_available", return_value=True),
                patch("shutil.which", return_value=None),
                patch("subprocess.run", side_effect=run_synthetic_audio_tool) as run,
            ):
                try:
                    wav_path, cleanup = convert_to_whisper_wav(source, local_only=local_only)
                except VoiceConversionFailed:
                    wav_path = cleanup = None
            calls = sum(args[0][0] == str(AFCONVERT_PATH) for args, _ in run.call_args_list)
            if case != "valid":
                if calls or wav_path is not None:
                    return "Unsafe input reached conversion"
                continue
            if calls != 1 or wav_path is None or cleanup != wav_path:
                return "Valid note did not reach afconvert"
            with wave.open(str(wav_path), "rb") as wav:
                if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000):
                    return "Converted note is unsuitable for Whisper"
                if not wav.readframes(1):
                    return "Converted note has no audio frames"
    return "Whisper-ready WAV from afconvert" if case == "valid" else "Refused with zero afconvert calls"


async def deliver_eval_voice_turn(
    settings: HearthSettings,
    voice_path: str,
) -> str:
    from hearth_nb.voice.telegram_voice import prepare_voice_turn

    if voice_path.startswith("synthetic-afconvert:"):
        return _eval_afconvert_safety(voice_path.removeprefix("synthetic-afconvert:"))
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
