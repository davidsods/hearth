"""HEA-57: afconvert/ffmpeg prep before whisper-cli (hermetic subprocess mocks)."""

from __future__ import annotations

import asyncio
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from hearth_nb.app import HearthSettings
from hearth_nb.voice.telegram_voice import (
    VOICE_EMPTY_TRANSCRIPT_REPLY,
    VOICE_SETUP_REPLY,
    VOICE_TRANSCRIBE_FAILED_REPLY,
    VOICE_UNREADABLE_REPLY,
    prepare_voice_turn,
)
from hearth_nb.voice.transcribe import (
    AFCONVERT_PATH,
    MAX_VOICE_BYTES,
    VoiceConversionFailed,
    VoiceConversionUnavailable,
    WhisperCliTranscriber,
    WhisperTranscriptionFailed,
    _ffmpeg_convert_cmd,
    convert_to_whisper_wav,
    resolve_whisper_model,
)


def _settings(tmp_path: Path) -> HearthSettings:
    return HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="m",
        ollama_num_ctx=4096,
        ollama_api_key="k",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
        intent_router_mode="deterministic",
        tracing_enabled=False,
    )


def _patch_run(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    def run(cmd, **kwargs):
        if Path(cmd[0]).name == "afinfo":
            return _afinfo_result()
        return handler(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize(
    ("available", "override", "expected"),
    [
        (("ggml-base.en.bin", "ggml-small.en.bin"), "", "ggml-small.en.bin"),
        (("ggml-base.en.bin",), "", "ggml-base.en.bin"),
        ((), "", None),
        (("ggml-small.en.bin", "custom.bin"), "~/.hearth/models/custom.bin", "custom.bin"),
        (("ggml-small.en.bin",), "~/.hearth/models/missing.bin", None),
    ],
)
def test_resolve_whisper_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    available: tuple[str, ...],
    override: str,
    expected: str | None,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_WHISPER_MODEL", override)
    monkeypatch.setattr("hearth_nb.voice.transcribe.detect_physical_ram_gib", lambda: 24)
    models = tmp_path / ".hearth" / "models"
    models.mkdir(parents=True)
    for name in available:
        (models / name).touch()

    assert resolve_whisper_model() == (models / expected if expected else None)


def test_convert_ogg_afconvert_wav_skip_and_ffmpeg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ogg = tmp_path / "voice.ogg"
    ogg.write_bytes(b"ogg")
    wav_out = tmp_path / "voice.whisper.wav"
    calls: list[list[str]] = []

    def ok(cmd, **_kw):
        calls.append(cmd)
        if cmd[0] != str(AFCONVERT_PATH):
            Path(cmd[-1]).write_bytes(b"w")
        else:
            wav_out.write_bytes(b"wav")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("hearth_nb.voice.transcribe.afconvert_available", lambda: True)
    _patch_run(monkeypatch, ok)
    inp, cleanup = convert_to_whisper_wav(ogg)
    assert inp == wav_out and cleanup == wav_out
    assert calls[0] == [
        str(AFCONVERT_PATH),
        "-f",
        "WAVE",
        "-d",
        "LEI16@16000",
        "-c",
        "1",
        str(ogg),
        str(wav_out),
    ]

    wav = tmp_path / "n.WAV"
    wav.write_bytes(b"w")
    calls.clear()
    assert convert_to_whisper_wav(wav) == (wav, None) and not calls

    calls.clear()
    monkeypatch.setattr("hearth_nb.voice.transcribe.afconvert_available", lambda: False)
    monkeypatch.setattr("hearth_nb.voice.transcribe.shutil.which", lambda n: "/bin/ffmpeg" if n == "ffmpeg" else None)
    convert_to_whisper_wav(ogg)
    assert calls[0] == _ffmpeg_convert_cmd("/bin/ffmpeg", ogg, wav_out)


@pytest.mark.parametrize("local_only", [False, True], ids=["actions-off", "actions-on"])
@pytest.mark.parametrize(
    ("kind", "file_type", "duration"),
    [
        ("remote", "WAVE", "1"),
        ("directory", "WAVE", "1"),
        ("unsupported", "AIFF", "1"),
        ("oversized", "WAVE", "1"),
        ("overlong", "WAVE", "120.001"),
        ("unverified", "WAVE", ""),
        ("valid", "WAVE", "120"),
    ],
)
def test_hea599_afconvert_requires_verified_local_audio(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    local_only: bool, kind: str, file_type: str, duration: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    source = tmp_path / "note.m4a"
    if kind == "remote":
        source = Path("https://example.invalid/note.m4a")
        source.parent.mkdir(parents=True)
    if kind == "directory":
        source.mkdir()
    else:
        source.write_bytes(b"synthetic audio")
    if kind == "oversized":
        with source.open("r+b") as audio:
            audio.truncate(MAX_VOICE_BYTES + 1)
    if kind == "valid":
        with source.open("r+b") as audio:
            audio.truncate(MAX_VOICE_BYTES)

    commands = []

    def run(cmd, **_kwargs):
        commands.append(Path(cmd[0]).name)
        if Path(cmd[0]).name == "afinfo":
            return _afinfo_result(file_type, duration)
        assert cmd[0] == str(AFCONVERT_PATH)
        assert cmd[1:7] == ["-f", "WAVE", "-d", "LEI16@16000", "-c", "1"]
        with wave.open(cmd[-1], "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            wav.writeframes(bytes(32))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    # Stand in for the system audio binaries, including discovery on non-Mac CI.
    is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda path: path == AFCONVERT_PATH or is_file(path))
    monkeypatch.setattr(subprocess, "run", run)
    if kind == "valid":
        wav_path, cleanup = convert_to_whisper_wav(source, local_only=local_only)
        assert commands == ["afinfo", "afconvert"]
        assert cleanup == wav_path
        with wave.open(str(wav_path), "rb") as wav:
            assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
    else:
        with pytest.raises(VoiceConversionFailed, match="audio conversion failed"):
            convert_to_whisper_wav(source, local_only=local_only)
        assert "afconvert" not in commands
        assert not source.with_suffix(".whisper.wav").exists()


def _afinfo_result(file_type: str = "Oggf", duration: str = "1") -> SimpleNamespace:
    return SimpleNamespace(
        returncode=0,
        stdout=f"""<audio_info xmlns="http://apple.com/core_audio/audio_info">
          <audio_file><file_type>'{file_type}'</file_type><tracks>
            <track><duration units="sec">{duration}</duration></track>
          </tracks></audio_file>
        </audio_info>""",
    )


def test_convert_no_tool_vs_failed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ogg = tmp_path / "v.ogg"
    ogg.write_bytes(b"ogg")
    monkeypatch.setattr("hearth_nb.voice.transcribe.afconvert_available", lambda: False)
    monkeypatch.setattr("hearth_nb.voice.transcribe.shutil.which", lambda _n: None)
    with pytest.raises(VoiceConversionUnavailable):
        convert_to_whisper_wav(ogg)

    def bad(_cmd, **_kw):
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr("hearth_nb.voice.transcribe.afconvert_available", lambda: True)
    monkeypatch.setattr("hearth_nb.voice.transcribe.shutil.which", lambda _n: None)
    _patch_run(monkeypatch, bad)
    with pytest.raises(VoiceConversionFailed):
        convert_to_whisper_wav(ogg)


def test_afconvert_fail_ffmpeg_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ogg = tmp_path / "voice.ogg"
    ogg.write_bytes(b"ogg")
    wav_out = tmp_path / "voice.whisper.wav"
    calls: list[list[str]] = []

    def staged(cmd, **_kw):
        calls.append(cmd)
        if cmd[0] == str(AFCONVERT_PATH):
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        Path(cmd[-1]).write_bytes(b"wav")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("hearth_nb.voice.transcribe.afconvert_available", lambda: True)
    monkeypatch.setattr("hearth_nb.voice.transcribe.shutil.which", lambda n: "/opt/ffmpeg" if n == "ffmpeg" else None)
    _patch_run(monkeypatch, staged)
    inp, cleanup = convert_to_whisper_wav(ogg)
    assert inp == wav_out and cleanup == wav_out
    assert len(calls) == 2
    assert calls[1] == _ffmpeg_convert_cmd("/opt/ffmpeg", ogg, wav_out)


def test_whisper_and_prepare_error_replies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ogg = tmp_path / "voice.ogg"
    ogg.write_bytes(b"ogg")
    cli = tmp_path / "whisper-cli"
    cli.write_text("#!/bin/sh\nexit 1\n")
    cli.chmod(0o755)
    model = tmp_path / "m.bin"
    model.write_bytes(b"m")

    def staged(cmd, **_kw):
        if cmd[0] == str(AFCONVERT_PATH):
            Path(cmd[-1]).write_bytes(b"wav")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr("hearth_nb.voice.transcribe.afconvert_available", lambda: True)
    _patch_run(monkeypatch, staged)
    with pytest.raises(WhisperTranscriptionFailed):
        WhisperCliTranscriber(cli, model)._transcribe_sync(ogg)

    monkeypatch.setattr("hearth_nb.voice.transcribe.afconvert_available", lambda: False)
    monkeypatch.setattr("hearth_nb.voice.transcribe.shutil.which", lambda _n: None)
    _, _, setup = asyncio.run(
        prepare_voice_turn(_settings(tmp_path), download_path=ogg, duration_sec=1, declared_bytes=10, transcriber=WhisperCliTranscriber(cli, model))
    )
    assert setup == VOICE_SETUP_REPLY and setup != VOICE_EMPTY_TRANSCRIPT_REPLY

    def both_fail(_cmd, **_kw):
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr("hearth_nb.voice.transcribe.afconvert_available", lambda: True)
    monkeypatch.setattr("hearth_nb.voice.transcribe.shutil.which", lambda n: "/bin/ffmpeg" if n == "ffmpeg" else None)
    _patch_run(monkeypatch, both_fail)
    _, _, unreadable = asyncio.run(
        prepare_voice_turn(_settings(tmp_path), download_path=ogg, duration_sec=1, declared_bytes=10, transcriber=WhisperCliTranscriber(cli, model))
    )
    assert unreadable == VOICE_UNREADABLE_REPLY and unreadable != VOICE_SETUP_REPLY

    _patch_run(monkeypatch, staged)
    _, _, failed = asyncio.run(
        prepare_voice_turn(_settings(tmp_path), download_path=ogg, duration_sec=1, declared_bytes=10, transcriber=WhisperCliTranscriber(cli, model))
    )
    assert failed == VOICE_TRANSCRIBE_FAILED_REPLY
    assert "could not make out" not in (failed or "").lower()


def test_whisper_timeout_cleans_converted_wav(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ogg = tmp_path / "voice.ogg"
    ogg.write_bytes(b"ogg")
    wav_out = tmp_path / "voice.whisper.wav"
    cli = tmp_path / "whisper-cli"
    cli.write_text("#!/bin/sh\nsleep 9\n")
    cli.chmod(0o755)
    model = tmp_path / "m.bin"
    model.write_bytes(b"m")

    def staged(cmd, **kw):
        if cmd[0] == str(AFCONVERT_PATH):
            wav_out.write_bytes(b"wav")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 0))

    monkeypatch.setattr("hearth_nb.voice.transcribe.afconvert_available", lambda: True)
    _patch_run(monkeypatch, staged)
    with pytest.raises(WhisperTranscriptionFailed):
        WhisperCliTranscriber(cli, model)._transcribe_sync(ogg)
    assert not wav_out.exists()
