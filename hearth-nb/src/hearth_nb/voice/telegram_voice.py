"""Download path, limits, and replies for inbound Telegram voice (HEA-57)."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from hearth_nb.documents.files import make_download_dir
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.explicit_web_search import web_lookup_restricted
from hearth_nb.secret_redaction import redact_credentials
from hearth_nb.voice import VOICE_ACTIONS_FLAG, voice_actions_enabled
from hearth_nb.voice.transcribe import (
    MAX_VOICE_BYTES,
    MAX_VOICE_DURATION_SEC,
    SILENCE_PEAK_AMPLITUDE as SILENCE_PEAK_AMPLITUDE,
    AudioLevel,
    TranscriptionResult,
    VoiceConversionFailed,
    VoiceConversionUnavailable,
    VoiceTranscriber,
    ambiguous_bare_you,
    convert_to_whisper_wav,
    measure_wav_level,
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
VOICE_CREDENTIAL_REPLY = "That voice note contains credentials. Send a new recording without them."


def voice_oversize(duration: float | None, size: int | None) -> bool:
    return (duration or 0) > MAX_VOICE_DURATION_SEC or (size or 0) > MAX_VOICE_BYTES

_WHISPER_ANNOTATION = re.compile(
    r"\[\s*(?:blank_audio|silence|music|noise|inaudible)\s*\]"
    r"|\(\s*(?:water\s+splashing|music|silence|noise|wind\s+blowing|static|"
    r"inaudible|background\s+noise)\s*\)"
    r"|[♩♪♫♬🎵🎶][\ufe0e\ufe0f]?",
    re.IGNORECASE,
)
# Compatibility for injected transcribers without embedded audio-level metadata.
# WhisperCliTranscriber supplies the level from the very same converted WAV.
def _audio_level_from_source(path: Path) -> AudioLevel:
    converted: Path | None = None
    try:
        wav_path, converted = convert_to_whisper_wav(path, local_only=voice_actions_enabled())
        return measure_wav_level(wav_path)
    except Exception:
        logger.info("Telegram voice audio level unavailable", exc_info=True)
        return "unavailable"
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
    if ambiguous_bare_you(transcript, result):
        if audio_path is None:
            return True
        level = result.audio_level
        if level is None:
            level = await asyncio.to_thread(_audio_level_from_source, audio_path)
        # Keep spoken or unmeasurable "You" with low-confidence metadata as before.
        if level != "silent":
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
    if voice_oversize(duration_sec, declared_bytes):
        return None, {}, VOICE_OVERSIZE_REPLY
    enhanced = voice_actions_enabled()
    actual_size = download_path.stat().st_size if (enhanced or not declared_bytes) and download_path.is_file() else 0
    if actual_size > MAX_VOICE_BYTES:
        return None, {}, VOICE_OVERSIZE_REPLY
    if enhanced and not actual_size:
        return None, {}, VOICE_UNREADABLE_REPLY
    setup_reply = VOICE_SETUP_REPLY.replace("HEARTH_NB_VOICE_ENABLED", VOICE_ACTIONS_FLAG) if enhanced else VOICE_SETUP_REPLY
    engine = transcriber or resolve_voice_transcriber()
    if engine is None:
        return None, {}, setup_reply
    try:
        result: TranscriptionResult = await engine.transcribe_file(download_path)
    except VoiceConversionUnavailable:
        logger.warning("Telegram voice conversion unavailable")
        return None, {}, setup_reply
    except VoiceConversionFailed:
        logger.warning("Telegram voice conversion failed for file")
        return None, {}, VOICE_UNREADABLE_REPLY
    except WhisperTranscriptionFailed:
        logger.warning("Telegram voice whisper-cli failed")
        return None, {}, VOICE_TRANSCRIBE_FAILED_REPLY
    except Exception:
        logger.warning("Telegram voice transcription failed", exc_info=True)
        return None, {}, VOICE_TRANSCRIBE_FAILED_REPLY
    # Check before the sanitizer can drop a privacy instruction along with an entire line.
    restricted = enhanced and web_lookup_restricted(result.text.replace("\x00", ""))
    transcript = sanitize_document_text(result.text)
    if enhanced and (redact_credentials(result.text) != result.text or redact_credentials(transcript) != transcript):
        return None, {}, VOICE_CREDENTIAL_REPLY
    if await _has_no_speech(transcript, result, download_path):
        return None, {}, VOICE_EMPTY_TRANSCRIPT_REPLY
    meta: dict = {"inbound_voice": True}
    if enhanced:
        meta["voice_web_restricted"] = restricted or web_lookup_restricted(transcript)
        # Sanitization can drop a follow-on clause before the fast search check.
        meta["voice_transcript_unchanged"] = transcript == result.text.strip()
    if result.confidence is None:
        # Treat unscored transcripts as low confidence for approval checks only.
        meta["voice_low_confidence"] = True
    elif is_low_confidence(result):
        meta["voice_low_confidence"] = True
        meta["voice_heard_for_note"] = transcript
    return transcript, meta, None


def make_voice_download_dir(settings: HearthSettings) -> Path:
    return make_download_dir(settings.data_dir)


def voice_temp_cleanup(tmp_dir: Path | None, *, required: bool = False) -> None:
    if tmp_dir is not None:
        shutil.rmtree(tmp_dir, ignore_errors=not required)
