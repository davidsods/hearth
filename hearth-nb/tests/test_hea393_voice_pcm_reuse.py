"""Synthetic Ogg benchmark: Whisper and level measurement share one conversion."""

import asyncio
import json
import struct
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from hearth_nb.voice import telegram_voice, transcribe


@pytest.mark.parametrize("peak, expected", [(0, None), (255, None), (256, "You."), (8000, "You."), (None, "You.")])
def test_ambiguous_ogg_reuses_whisper_wav(tmp_path, monkeypatch, peak, expected):
    source = tmp_path / "incoming.ogg"
    source.write_bytes(b"synthetic test voice")
    converted = tmp_path / "incoming.whisper.wav"
    conversions = []

    def convert(path, *, local_only=False):
        conversions.append(path)
        assert path == source
        if peak is None:
            converted.write_bytes(b"not a wave")
        else:
            with wave.open(str(converted), "wb") as wav:
                wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                wav.writeframes(struct.pack("<h", peak) * 16)
        return converted, converted

    def fake_whisper(command, **kwargs):
        assert Path(command[command.index("-f") + 1]) == converted
        output = command[command.index("-of") + 1]
        Path(output + ".json").write_text(json.dumps({"text": "You."}))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(transcribe, "convert_to_whisper_wav", convert)
    monkeypatch.setattr(telegram_voice, "convert_to_whisper_wav", convert)
    monkeypatch.setattr(transcribe.subprocess, "run", fake_whisper)
    engine = transcribe.WhisperCliTranscriber(tmp_path / "whisper-cli", tmp_path / "model")
    text, metadata, reply = asyncio.run(telegram_voice.prepare_voice_turn(
        None, download_path=source, duration_sec=1, declared_bytes=None, transcriber=engine,
    ))

    assert conversions == [source]
    assert text == expected
    if expected is None:
        assert reply == telegram_voice.VOICE_EMPTY_TRANSCRIPT_REPLY
    else:
        assert reply is None and metadata["voice_low_confidence"]
    assert not converted.exists()
    assert not list(tmp_path.glob("*.wout.*"))
