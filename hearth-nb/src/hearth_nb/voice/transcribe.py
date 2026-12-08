"""Local speech-to-text via whisper.cpp ``whisper-cli`` (MIT), external binary."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)

HEARTH_NB_WHISPER_CLI_ENV = "HEARTH_NB_WHISPER_CLI"
HEARTH_NB_WHISPER_MODEL_ENV = "HEARTH_NB_WHISPER_MODEL"
LOW_CONFIDENCE_THRESHOLD = 0.55
MAX_VOICE_DURATION_SEC = 120
MAX_VOICE_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class TranscriptionResult:
    text: str
    confidence: float | None


class VoiceTranscriber(Protocol):
    async def transcribe_file(self, path: Path) -> TranscriptionResult: ...


@dataclass
class WhisperCliTranscriber:
    cli_path: Path
    model_path: Path

    async def transcribe_file(self, path: Path) -> TranscriptionResult:
        return await asyncio.to_thread(self._transcribe_sync, path)

    def _transcribe_sync(self, path: Path) -> TranscriptionResult:
        out = path.with_suffix(path.suffix + ".wout")
        json_path = Path(f"{out}.json")
        json_path.unlink(missing_ok=True)
        cmd = [
            str(self.cli_path),
            "-m",
            str(self.model_path),
            "-f",
            str(path),
            "-oj",
            "-of",
            str(out),
            "-np",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        try:
            if proc.returncode != 0:
                logger.warning("whisper-cli failed exit=%s", proc.returncode)
                return TranscriptionResult("", None)
            return _parse_whisper_output(json_path, Path(f"{out}.txt"))
        finally:
            json_path.unlink(missing_ok=True)
            Path(f"{out}.txt").unlink(missing_ok=True)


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


def resolve_whisper_model() -> Path | None:
    from hearth_nb.settings import get_settings

    raw = get_settings().whisper_model.strip()
    path = Path(raw).expanduser() if raw else Path.home() / ".hearth" / "models" / "ggml-base.en.bin"
    return path if path.is_file() else None


def resolve_voice_transcriber() -> WhisperCliTranscriber | None:
    cli, model = resolve_whisper_cli(), resolve_whisper_model()
    return WhisperCliTranscriber(cli, model) if cli and model else None