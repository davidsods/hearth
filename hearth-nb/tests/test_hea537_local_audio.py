"""Local audio authorization and cleanup at the Whisper subprocess boundary."""

import asyncio
import json
import subprocess
import wave
from pathlib import Path

import pytest


@pytest.mark.parametrize("scenario", ["permission-off", "connection-refused", "whisper-failed"])
def test_local_audio_refusal_or_failure_leaves_source_untouched(tmp_path, monkeypatch, scenario):
    from hearth_nb.voice.local_audio import transcribe_local_audio

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    data = tmp_path / "data"
    data.mkdir()
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    source = recordings / "memo.wav"
    with wave.open(str(source), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\0\0" * 16000)
    original = source.read_bytes()

    cli, model = tmp_path / "whisper-cli", tmp_path / "model.bin"
    cli.touch(mode=0o700)
    model.touch()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    monkeypatch.setenv("HEARTH_NB_WHISPER_CLI", str(cli))
    monkeypatch.setenv("HEARTH_NB_WHISPER_MODEL", str(model))
    monkeypatch.setenv("HEARTH_FILE_SEARCH_ROOTS", str(recordings))
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "0" if scenario == "permission-off" else "1")
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1" if scenario == "connection-refused" else "0")

    copies = []

    def fail_whisper(cmd, **kwargs):
        assert scenario == "whisper-failed", "A refused recording reached Whisper"
        assert cmd[0] == str(cli)
        copied = Path(cmd[cmd.index("-f") + 1])
        assert copied != source
        assert copied.read_bytes() == original
        assert copied.parent.stat().st_mode & 0o077 == 0
        copies.append(copied)
        output = Path(cmd[cmd.index("-of") + 1] + ".json")
        output.write_text(json.dumps({"text": "An unfinished transcript."}), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.setattr(subprocess, "run", fail_whisper)
    result = asyncio.run(transcribe_local_audio(source))

    assert result.transcript is None
    assert source.read_bytes() == original
    if scenario == "whisper-failed":
        assert result.reply == "Local transcription failed. Try again with a valid PCM WAV recording."
        assert copies and all(not copy.parent.exists() for copy in copies)
    elif scenario == "connection-refused":
        assert result.reply == "I can't read that file. Select an available folder in Connections."
    else:
        assert result.reply == "Local file reading is turned off."
