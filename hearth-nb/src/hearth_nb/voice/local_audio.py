"""Transcribe an authorized local PCM WAV without keeping a recording or transcript."""

from __future__ import annotations

import asyncio
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path

from hearth_nb import connection_scopes
from hearth_nb.documents.limits import COULD_NOT_READ
from hearth_nb.file_read_turn import NO_FOLDERS, OUTSIDE, _copy_local_file
from hearth_nb.flags import flag_env_value
from hearth_nb.settings import get_settings
from hearth_nb.tools import file_search
from hearth_nb.voice.transcribe import (
    MAX_VOICE_BYTES,
    MAX_VOICE_DURATION_SEC,
    WhisperCliTranscriber,
    WhisperTranscriptionFailed,
    resolve_whisper_cli,
    resolve_whisper_model,
)


@dataclass(frozen=True)
class LocalAudioResult:
    transcript: str | None = None
    reply: str | None = None


async def transcribe_local_audio(path: Path) -> LocalAudioResult:
    """Apply local file-read permission and transcribe only the bounded private copy."""
    if not flag_env_value("HEARTH_NB_FILE_READ"):
        return LocalAudioResult(reply="Local file reading is turned off.")

    scoped = connection_scopes.enabled()
    roots = (
        file_search.expand_search_roots()
        if scoped or get_settings().file_search_roots.strip()
        else []
    )
    if not roots:
        reply = connection_scopes.denied(connection_scopes.FILE_DENIED) if scoped else NO_FOLDERS
        return LocalAudioResult(reply=reply)
    if (source := file_search.path_allowed_for_read(path, roots)) is None:
        reply = connection_scopes.denied(connection_scopes.FILE_DENIED) if scoped else OUTSIDE
        return LocalAudioResult(reply=reply)

    invalid_wav = "Use a valid PCM WAV recording."
    try:
        with tempfile.TemporaryDirectory(prefix="hearth-local-audio-") as directory:
            # A fixed .wav name makes the existing transcriber use the validated copy directly.
            copied = Path(directory) / "recording.wav"
            failure = await asyncio.to_thread(_copy_local_file, source, copied, roots, MAX_VOICE_BYTES)
            if failure:
                return LocalAudioResult(reply=failure)
            try:
                with wave.open(str(copied), "rb") as wav:
                    frames = wav.getnframes()
                    if frames > MAX_VOICE_DURATION_SEC * wav.getframerate():
                        return LocalAudioResult(
                            reply=f"That recording is too long. Use a recording of {MAX_VOICE_DURATION_SEC} seconds or less."
                        )
                    if not frames:
                        return LocalAudioResult(reply=invalid_wav)
            except (wave.Error, EOFError):
                return LocalAudioResult(reply=invalid_wav)

            cli, model = resolve_whisper_cli(), resolve_whisper_model()
            if not cli or not model:
                return LocalAudioResult(reply="Set up the local Whisper CLI and model to transcribe recordings.")
            try:
                result = await WhisperCliTranscriber(cli, model).transcribe_file(copied)
            except (OSError, WhisperTranscriptionFailed):
                return LocalAudioResult(reply="Local transcription failed. Try again with a valid PCM WAV recording.")
            if not result.text:
                return LocalAudioResult(reply="Whisper found no speech in that recording.")
            return LocalAudioResult(transcript=result.text)
    except OSError:
        return LocalAudioResult(reply=COULD_NOT_READ)
