"""Download path, limits, and replies for inbound Telegram voice (HEA-57)."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import sys
import wave
from array import array
from pathlib import Path
from typing import TYPE_CHECKING

from hearth_nb.documents.files import make_download_dir
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.voice.transcribe import (
    MAX_VOICE_BYTES,
    MAX_VOICE_DURATION_SEC,
    TranscriptionResult,
    VoiceConversionFailed,
    VoiceConversionUnavailable,
    VoiceTranscriber,
    convert_to_whisper_wav,
    WhisperTranscriptionFailed,
    is_low_confidence,
    resolve_voice_transcriber,
)

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings

logger = logging.getLogger(__name__)

VOICE_SETUP_REPLY = (
    "Voice notes need local setup on this Mac. Run:\n"
    "  bash hearth-nb/scripts/setup-voice-whisper.sh\n"
    "Then set HEARTH_NB_VOICE_ENABLED=1 and restart the nb Telegram bot."
)
VOICE_OVERSIZE_REPLY = (
    "That voice note is too long or too large (max 2 minutes / 20 MB). "
    "Send a shorter message or type your question."
)
VOICE_DOWNLOAD_ERROR_REPLY = "I could not download that voice note. Please try again."
VOICE_EMPTY_TRANSCRIPT_REPLY = (
    "I could not make out any speech in that voice note. "
    "Try again closer to the mic or type your message."
)
VOICE_TRANSCRIBE_FAILED_REPLY = (
    "Local transcription failed. Check whisper-cli and HEARTH_NB_WHISPER_MODEL, then try again."
)
VOICE_UNREADABLE_REPLY = (
    "I couldn't read that voice note. Try again or type your message."
)

_WHISPER_ANNOTATION = re.compile(
    r"\[\s*(?:blank_audio|silence|music|noise|inaudible)\s*\]"
    r"|\(\s*(?:water\s+splashing|music|silence|noise|wind\s+blowing|static|"
    r"inaudible|background\s+noise)\s*\)"
    r"|[♩♪♫♬🎵🎶][\ufe0e\ufe0f]?",
    re.IGNORECASE,
)
_WHISPER_SILENCE_HALLUCINATION = re.compile(r"you[.!?]*", re.IGNORECASE)


# HEA-283: whisper-cli -oj output carries no token probabilities, so confidence is
# normally None and a bare "You" cannot be classified from confidence. Boundary: an
# unscored or low-confidence bare "You" is no speech only when the decoded audio is
# (near) silent, i.e. peak 16-bit amplitude below ~-42 dBFS. Audible audio keeps "You"
# as speech, flagged low confidence when whisper left it unscored. If the audio cannot
# be measured (e.g. the second decode fails), it is kept as speech. A scored "You" at or above the low-confidence
# threshold is always kept.
SILENCE_PEAK_AMPLITUDE = 256


def _audio_is_silent(path: Path) -> bool | None:
    """True/False if the voice note's peak amplitude is below/at the silence level; None if unmeasurable."""
    converted: Path | None = None
    try:
        wav_path, converted = convert_to_whisper_wav(path)
        with wave.open(str(wav_path), "rb") as wav:
            width = wav.getsampwidth()
            frames = wav.readframes(wav.getnframes())
        if width == 1:
            peak = max((abs(b - 128) * 256 for b in frames), default=0)
        elif width == 2:
            samples = array("h")
            samples.frombytes(frames[: len(frames) - len(frames) % 2])
            if sys.byteorder == "big":
                samples.byteswap()
            peak = max((abs(x) for x in samples), default=0)
        else:
            return None
        return peak < SILENCE_PEAK_AMPLITUDE
    except Exception:
        logger.info("Telegram voice audio level unavailable", exc_info=True)
        return None
    finally:
        if converted is not None:
            converted.unlink(missing_ok=True)


def _has_audio_bytes(path: Path) -> bool:
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


async def _has_no_speech(
    transcript: str, result: TranscriptionResult, audio_path: Path | None = None
) -> bool:
    if not transcript:
        return True
    if _WHISPER_SILENCE_HALLUCINATION.fullmatch(transcript) and (
        result.confidence is None or is_low_confidence(result)
    ):
        if audio_path is None:
            return True
        # Fail open: keep "You" (flagged low confidence) unless the audio is measurably silent.
        if await asyncio.to_thread(_audio_is_silent, audio_path) is not True:
            # Fail open unless the note is empty: an empty file cannot hold a spoken "You".
            return not await asyncio.to_thread(_has_audio_bytes, audio_path)
        return True
    remainder, annotation_count = _WHISPER_ANNOTATION.subn("", transcript)
    return annotation_count > 0 and re.fullmatch(r"[\W_]*", remainder) is not None


def low_confidence_prefix(heard: str) -> str:
    snippet = heard.strip().replace("\n", " ")
    if len(snippet) > 120:
        snippet = snippet[:117] + "..."
    return f"(I might have misheard — I heard: {snippet!r})\n\n"


async def prepare_voice_turn(
    settings: HearthSettings,
    *,
    download_path: Path,
    duration_sec: int | None,
    declared_bytes: int | None,
    transcriber: VoiceTranscriber | None = None,
) -> tuple[str | None, dict, str | None]:
    if duration_sec is not None and duration_sec > MAX_VOICE_DURATION_SEC:
        return None, {}, VOICE_OVERSIZE_REPLY
    size = declared_bytes or (download_path.stat().st_size if download_path.is_file() else None)
    if size is not None and size > MAX_VOICE_BYTES:
        return None, {}, VOICE_OVERSIZE_REPLY
    engine = transcriber or resolve_voice_transcriber()
    if engine is None:
        return None, {}, VOICE_SETUP_REPLY
    try:
        result: TranscriptionResult = await engine.transcribe_file(download_path)
    except VoiceConversionUnavailable:
        logger.warning("Telegram voice conversion unavailable")
        return None, {}, VOICE_SETUP_REPLY
    except VoiceConversionFailed:
        logger.warning("Telegram voice conversion failed for file")
        return None, {}, VOICE_UNREADABLE_REPLY
    except WhisperTranscriptionFailed:
        logger.warning("Telegram voice whisper-cli failed")
        return None, {}, VOICE_TRANSCRIBE_FAILED_REPLY
    except Exception:
        logger.warning("Telegram voice transcription failed", exc_info=True)
        return None, {}, VOICE_TRANSCRIBE_FAILED_REPLY
    transcript = sanitize_document_text(result.text)
    if await _has_no_speech(transcript, result, download_path):
        return None, {}, VOICE_EMPTY_TRANSCRIPT_REPLY
    meta: dict = {"inbound_voice": True}
    if result.confidence is None:
        # Treat unscored transcripts as low confidence for approval checks only.
        meta["voice_low_confidence"] = True
    elif is_low_confidence(result):
        meta["voice_low_confidence"] = True
        meta["voice_heard_for_note"] = transcript
    return transcript, meta, None


def make_voice_download_dir(settings: HearthSettings) -> Path:
    return make_download_dir(settings.data_dir)


def voice_temp_cleanup(tmp_dir: Path | None) -> None:
    if tmp_dir is not None and tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
