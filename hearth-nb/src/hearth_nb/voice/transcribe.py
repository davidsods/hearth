"""Local speech-to-text via whisper.cpp ``whisper-cli`` (MIT), external binary."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import wave
from array import array
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Protocol
from xml.etree import ElementTree

from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.ollama_defaults import RAM_GIB_FOR_GPT_OSS, detect_physical_ram_gib

logger = logging.getLogger(__name__)

HEARTH_NB_WHISPER_CLI_ENV = "HEARTH_NB_WHISPER_CLI"
HEARTH_NB_WHISPER_MODEL_ENV = "HEARTH_NB_WHISPER_MODEL"
LOW_CONFIDENCE_THRESHOLD = 0.55
MAX_VOICE_DURATION_SEC = 120
MAX_VOICE_BYTES = 20 * 1024 * 1024
AFCONVERT_PATH = Path("/usr/bin/afconvert")
_AFINFO_PATH = "/usr/bin/afinfo"
_AFINFO_NAMESPACE = {"": "http://apple.com/core_audio/audio_info"}
# Core Audio file types corresponding to the local ffmpeg format allowlist.
_AFCONVERT_FORMATS = frozenset({
    "'adts'", "'flac'", "'MPG3'", "'m4af'", "'mp4f'", "'Oggf'", "'WAVE'", "'BW64'", "'RF64'",
})
CONVERT_TIMEOUT_SEC = 120
WHISPER_TIMEOUT_SEC = 300
WHISPER_BASE_MODEL_NAME = "ggml-base.en.bin"
WHISPER_SMALL_MODEL_NAME = "ggml-small.en.bin"
SILENCE_PEAK_AMPLITUDE = 256
_BARE_YOU = re.compile(r"you[.!?]*", re.IGNORECASE)
AudioLevel = Literal["silent", "audible", "unavailable"]



def afconvert_available() -> bool:
    return AFCONVERT_PATH.is_file()


class VoiceConversionUnavailable(Exception):
    """No macOS afconvert or ffmpeg on PATH."""


class VoiceConversionFailed(Exception):
    """A converter ran but did not produce whisper-ready audio."""


class WhisperTranscriptionFailed(Exception):
    """whisper-cli failed after audio was prepared."""


@dataclass(frozen=True)
class TranscriptionResult:
    text: str
    confidence: float | None
    # None means not measured by this transcriber; unavailable is an attempted measurement.
    audio_level: AudioLevel | None = None


class VoiceTranscriber(Protocol):
    async def transcribe_file(self, path: Path) -> TranscriptionResult: ...


def _is_wav(path: Path) -> bool:
    return path.suffix.lower() == ".wav"


def _ffmpeg_convert_cmd(ffmpeg: str, source: Path, dest: Path, *, local_only: bool = False) -> list[str]:
    input_options = [
        "-protocol_whitelist", "file", "-format_whitelist", "aac,flac,mp3,mov,ogg,wav", "-xerror",
    ] if local_only else []
    return [
        ffmpeg,
        "-nostdin",
        "-y",
        *input_options,
        "-i",
        str(source),
        "-ar",
        "16000",
        "-ac",
        "1",
        "-sample_fmt",
        "s16",
        str(dest),
    ]


def _verified_afconvert_source(source: Path) -> Path | None:
    # Path collapses a URL's double slash. Reject the scheme before making it absolute.
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:/", str(source)):
        return None
    source = source.absolute()
    try:
        info = source.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_VOICE_BYTES:
            return None
        # -r requests the real packet count instead of the header's estimate.
        probe = subprocess.run(
            [_AFINFO_PATH, "-r", "-x", str(source)],
            capture_output=True,
            text=True,
            check=False,
            timeout=CONVERT_TIMEOUT_SEC,
        )
        if probe.returncode != 0:
            return None
        report = ElementTree.fromstring(probe.stdout)
        files = report.findall("audio_file", _AFINFO_NAMESPACE)
        if len(files) != 1 or files[0].findtext("file_type", namespaces=_AFINFO_NAMESPACE) not in _AFCONVERT_FORMATS:
            return None
        tracks = files[0].findall("tracks/track", _AFINFO_NAMESPACE)
        if tracks and all(
            0 < float(track.findtext("duration[@units='sec']", "", _AFINFO_NAMESPACE)) <= MAX_VOICE_DURATION_SEC
            for track in tracks
        ):
            return source
    except (OSError, ValueError, subprocess.TimeoutExpired, ElementTree.ParseError):
        pass
    return None


def _afconvert_convert_cmd(source: Path, dest: Path) -> list[str]:
    return [
        str(AFCONVERT_PATH),
        "-f",
        "WAVE",
        "-d",
        "LEI16@16000",
        "-c",
        "1",
        str(source),
        str(dest),
    ]


def _run_audio_converter(cmd: list[str], *, tool: str, dest: Path) -> bool:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=CONVERT_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        logger.warning("voice audio conversion timed out tool=%s", tool)
        dest.unlink(missing_ok=True)
        return False
    if proc.returncode != 0 or not dest.is_file():
        logger.warning("voice audio conversion failed tool=%s exit=%s", tool, proc.returncode)
        dest.unlink(missing_ok=True)
        return False
    return True


def convert_to_whisper_wav(source: Path, *, local_only: bool = False) -> tuple[Path, Path | None]:
    """Return (whisper input path, temp wav to delete after transcription, if any)."""
    if _is_wav(source) and not local_only:
        return source, None
    dest = source.with_name(f"{source.stem}.whisper.wav")
    dest.unlink(missing_ok=True)
    ffmpeg = shutil.which("ffmpeg")
    afconvert = afconvert_available()
    if not afconvert and not ffmpeg:
        logger.warning("voice transcription: no afconvert or ffmpeg for format %s", source.suffix)
        raise VoiceConversionUnavailable("no audio converter")
    verified_source = _verified_afconvert_source(source) if afconvert else None
    if verified_source is not None and _run_audio_converter(
        _afconvert_convert_cmd(verified_source, dest), tool="afconvert", dest=dest
    ):
        return dest, dest
    if ffmpeg and _run_audio_converter(
        _ffmpeg_convert_cmd(ffmpeg, source, dest, local_only=local_only), tool="ffmpeg", dest=dest
    ):
        return dest, dest
    raise VoiceConversionFailed("audio conversion failed")


def ambiguous_bare_you(transcript: str, result: TranscriptionResult) -> bool:
    return bool(_BARE_YOU.fullmatch(transcript)) and (
        result.confidence is None or is_low_confidence(result)
    )


def measure_wav_level(path: Path) -> AudioLevel:
    """Classify peak PCM amplitude without altering or converting the WAV."""
    try:
        with wave.open(str(path), "rb") as wav:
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
            return "unavailable"
        return "silent" if peak < SILENCE_PEAK_AMPLITUDE else "audible"
    except Exception:
        logger.info("Voice WAV level unavailable", exc_info=True)
        return "unavailable"


def _unlink_whisper_sidecars(out_base: Path) -> None:
    Path(f"{out_base}.json").unlink(missing_ok=True)
    Path(f"{out_base}.txt").unlink(missing_ok=True)


@dataclass
class WhisperCliTranscriber:
    cli_path: Path
    model_path: Path
    local_only: bool = False

    async def transcribe_file(self, path: Path) -> TranscriptionResult:
        return await asyncio.to_thread(self._transcribe_sync, path)

    def _transcribe_sync(self, path: Path) -> TranscriptionResult:
        converted: Path | None = None
        out_base: Path | None = None
        try:
            whisper_input, converted = convert_to_whisper_wav(path, local_only=self.local_only)
            out_base = whisper_input.with_suffix(whisper_input.suffix + ".wout")
            json_path = Path(f"{out_base}.json")
            json_path.unlink(missing_ok=True)
            cmd = [
                str(self.cli_path),
                "-m",
                str(self.model_path),
                "-f",
                str(whisper_input),
                "-oj",
                "-of",
                str(out_base),
                "-np",
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=WHISPER_TIMEOUT_SEC,
                )
                if self.local_only and proc.returncode == -signal.SIGABRT:
                    # Metal may be unavailable to a restricted local process.
                    json_path.unlink(missing_ok=True)
                    proc = subprocess.run(
                        [*cmd, "-ng"], capture_output=True, text=True, check=False, timeout=WHISPER_TIMEOUT_SEC,
                    )
            except subprocess.TimeoutExpired:
                logger.warning("whisper-cli timed out after %ss", WHISPER_TIMEOUT_SEC)
                raise WhisperTranscriptionFailed("timeout") from None
            if proc.returncode != 0:
                logger.warning("whisper-cli failed exit=%s", proc.returncode)
                raise WhisperTranscriptionFailed(f"exit {proc.returncode}")
            result = _parse_whisper_output(json_path, Path(f"{out_base}.txt"))
            if ambiguous_bare_you(sanitize_document_text(result.text), result):
                # Measure the exact PCM already used by whisper, before its temp file is removed.
                return replace(result, audio_level=measure_wav_level(whisper_input))
            return result
        finally:
            if out_base is not None:
                _unlink_whisper_sidecars(out_base)
            if converted is not None:
                converted.unlink(missing_ok=True)


def _parse_whisper_output(json_path: Path, txt_path: Path) -> TranscriptionResult:
    text, confidence = "", None
    if json_path.is_file():
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
            segs = data.get("transcription") or data.get("segments") or []
            parts, probs = [], []
            for seg in segs if isinstance(segs, list) else []:
                if isinstance(seg, dict) and isinstance(seg.get("text"), str):
                    parts.append(seg["text"].strip())
                p = seg.get("p") if isinstance(seg, dict) else None
                if isinstance(p, (int, float)):
                    probs.append(float(p))
                elif isinstance(seg, dict) and isinstance(seg.get("avg_logprob"), (int, float)):
                    probs.append(math.exp(min(0.0, float(seg["avg_logprob"]))))
            text = " ".join(parts).strip() or str(data.get("text") or "").strip()
            confidence = sum(probs) / len(probs) if probs else None
        except (json.JSONDecodeError, TypeError):
            pass
    if not text and txt_path.is_file():
        text = txt_path.read_text(encoding="utf-8", errors="replace").strip()
    return TranscriptionResult(text=text, confidence=confidence)


def is_low_confidence(result: TranscriptionResult) -> bool:
    return result.confidence is not None and result.confidence < LOW_CONFIDENCE_THRESHOLD


def resolve_whisper_cli() -> Path | None:
    from hearth_nb.settings import get_settings

    override = get_settings().whisper_cli.strip()
    if override:
        path = Path(override).expanduser()
        return path if path.is_file() and os.access(path, os.X_OK) else None
    for name in ("whisper-cli", "whisper-cpp"):
        found = shutil.which(name)
        if found:
            return Path(found)
    for default in (Path("/opt/homebrew/bin/whisper-cli"), Path("/usr/local/bin/whisper-cli")):
        if default.is_file():
            return default
    return None


def whisper_model_name_for_ram(ram_gib: int) -> str:
    """Prefer small.en from the HEA-46 24 GiB tier up."""
    if ram_gib >= RAM_GIB_FOR_GPT_OSS:
        return WHISPER_SMALL_MODEL_NAME
    return WHISPER_BASE_MODEL_NAME


def resolve_whisper_model() -> Path | None:
    from hearth_nb.settings import get_settings

    raw = get_settings().whisper_model.strip()
    if raw:
        path = Path(raw).expanduser()
        return path if path.is_file() else None
    models = Path.home() / ".hearth" / "models"
    preferred = whisper_model_name_for_ram(detect_physical_ram_gib())
    fallback = WHISPER_BASE_MODEL_NAME if preferred == WHISPER_SMALL_MODEL_NAME else WHISPER_SMALL_MODEL_NAME
    for name in (preferred, fallback):
        path = models / name
        if path.is_file():
            return path
    return None


def resolve_voice_transcriber() -> WhisperCliTranscriber | None:
    from hearth_nb.voice import voice_actions_enabled

    cli, model = resolve_whisper_cli(), resolve_whisper_model()
    return WhisperCliTranscriber(cli, model, local_only=voice_actions_enabled()) if cli and model else None
