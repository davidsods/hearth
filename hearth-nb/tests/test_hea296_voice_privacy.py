"""HEA-296 acceptance tests for local transcription and voice file cleanup."""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hearth_nb.app import HearthSettings
from hearth_nb.channels.telegram import build_telegram_channel
from hearth_nb.voice import transcribe
from hearth_nb.voice.telegram_voice import (
    VOICE_EMPTY_TRANSCRIPT_REPLY,
    VOICE_TRANSCRIBE_FAILED_REPLY,
    VOICE_UNREADABLE_REPLY,
    prepare_voice_turn,
)
from test_nb_voice_telegram import _clear_nanobot_webui_import  # noqa: E402,F401

VOICE_FIXTURES = Path(__file__).resolve().parents[2] / "evals/fixtures/voice"
SPEECH_FIXTURE = VOICE_FIXTURES / "two_plus_two.ogg"
TRANSCRIPT = "What's two plus two?"
CHAT_ID = 111111111


@pytest.fixture
def settings(tmp_path: Path) -> HearthSettings:
    return HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
        tracing_enabled=False,
        telegram_allowed_chat_ids=(CHAT_ID,),
    )


def _stub_local_commands(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    transcript: str = TRANSCRIPT,
    whisper_timeout: bool = False,
    conversion_fails: bool = False,
    calls: list[str] | None = None,
) -> None:
    calls = [] if calls is None else calls
    whisper_cli = tmp_path / "whisper-cli"
    whisper_cli.touch(mode=0o700)
    model = tmp_path / "model.bin"
    model.touch()
    monkeypatch.setenv("HEARTH_NB_WHISPER_CLI", str(whisper_cli))
    monkeypatch.setenv("HEARTH_NB_WHISPER_MODEL", str(model))
    monkeypatch.setattr(transcribe, "afconvert_available", lambda: False)
    monkeypatch.setattr(transcribe.shutil, "which", lambda name: name if name == "ffmpeg" else None)

    def run(cmd: list[str], *, timeout: float, **_kwargs: object) -> subprocess.CompletedProcess:
        if cmd[0] == "ffmpeg":
            calls.append("ffmpeg")
            assert Path(cmd[cmd.index("-i") + 1]).read_bytes().startswith(b"OggS")
            # Even a failed converter may leave an output file behind.
            Path(cmd[-1]).write_bytes(b"converted WAV")
            return subprocess.CompletedProcess(cmd, int(conversion_fails))

        assert cmd[0] == str(whisper_cli)
        calls.append("whisper")
        assert Path(cmd[cmd.index("-f") + 1]).read_bytes() == b"converted WAV"
        out_base = cmd[cmd.index("-of") + 1]
        Path(f"{out_base}.json").write_text(
            json.dumps({"transcription": [{"text": transcript, "p": 0.95}]}),
            encoding="utf-8",
        )
        if whisper_timeout:
            calls.append("whisper-timeout")
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(transcribe.subprocess, "run", run)


def _process_voice(settings: HearthSettings, fixture: Path) -> tuple[AsyncMock, AsyncMock]:
    channel = build_telegram_channel(settings, "123456789:AAFakeTelegramTokenValue_abcdefghijk")
    audio = fixture.read_bytes()

    async def download_to_drive(*, custom_path: str) -> None:
        Path(custom_path).write_bytes(audio)

    download = AsyncMock(side_effect=download_to_drive)
    get_file = AsyncMock(return_value=SimpleNamespace(download_to_drive=download))
    channel._app = SimpleNamespace(bot=SimpleNamespace(get_file=get_file))
    channel.send = send = AsyncMock()
    channel._handle_message = handle = AsyncMock()
    message = SimpleNamespace(message_id=1, chat=SimpleNamespace(type="private"))
    voice = SimpleNamespace(file_id="synthetic-voice", duration=2, file_size=len(audio))

    asyncio.run(channel._process_inbound_voice(message, CHAT_ID, voice))

    get_file.assert_awaited_once_with(voice.file_id)
    download.assert_awaited_once()
    return send, handle


def test_transcription_returns_text_with_sockets_blocked(
    settings: HearthSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_local_commands(monkeypatch, tmp_path)
    download_path = tmp_path / "voice.ogg"
    download_path.write_bytes(SPEECH_FIXTURE.read_bytes())
    blocked_socket = Mock(side_effect=AssertionError("Socket access during local transcription"))

    async def transcribe_offline() -> tuple[str | None, dict, str | None]:
        # The event loop creates its own socketpair during startup.
        with monkeypatch.context() as patch:
            patch.setattr(socket, "socket", blocked_socket)
            patch.setattr(socket, "getaddrinfo", blocked_socket)
            return await prepare_voice_turn(
                settings, download_path=download_path, duration_sec=2, declared_bytes=None
            )

    transcript, metadata, reply = asyncio.run(transcribe_offline())

    blocked_socket.assert_not_called()
    assert transcript == TRANSCRIPT
    assert metadata["inbound_voice"] is True
    assert reply is None


@pytest.mark.parametrize(
    ("fixture", "transcript", "expected_reply"),
    [
        pytest.param(SPEECH_FIXTURE, TRANSCRIPT, None, id="success"),
        pytest.param(VOICE_FIXTURES / "silence.ogg", "", VOICE_EMPTY_TRANSCRIPT_REPLY, id="silence"),
        pytest.param(VOICE_FIXTURES / "noise.ogg", "[noise]", VOICE_EMPTY_TRANSCRIPT_REPLY, id="noise"),
        pytest.param(SPEECH_FIXTURE, TRANSCRIPT, VOICE_TRANSCRIBE_FAILED_REPLY, id="timeout"),
        pytest.param(SPEECH_FIXTURE, TRANSCRIPT, VOICE_UNREADABLE_REPLY, id="conversion-failure"),
    ],
)
def test_inbound_voice_temp_directory_is_empty(
    settings: HearthSettings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fixture: Path,
    transcript: str,
    expected_reply: str | None,
) -> None:
    calls: list[str] = []
    _stub_local_commands(
        monkeypatch,
        tmp_path,
        transcript=transcript,
        whisper_timeout=expected_reply == VOICE_TRANSCRIBE_FAILED_REPLY,
        conversion_fails=expected_reply == VOICE_UNREADABLE_REPLY,
        calls=calls,
    )

    send, handle = _process_voice(settings, fixture)

    if expected_reply is None:
        send.assert_not_awaited()
        handle.assert_awaited_once()
        assert handle.call_args.kwargs["content"] == transcript
    else:
        handle.assert_not_awaited()
        send.assert_awaited_once()
        assert send.call_args.args[0].content == expected_reply
    # Prove the case reached its intended stage, not an earlier unrelated failure.
    assert "ffmpeg" in calls
    if expected_reply == VOICE_UNREADABLE_REPLY:
        assert "whisper" not in calls
    else:
        assert "whisper" in calls
    if expected_reply == VOICE_TRANSCRIBE_FAILED_REPLY:
        assert "whisper-timeout" in calls
    else:
        assert "whisper-timeout" not in calls
    assert list((settings.data_dir / "inbound-tmp").iterdir()) == []


def test_inbound_voice_keeps_no_audio_without_a_keep_request(
    settings: HearthSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_local_commands(monkeypatch, tmp_path)

    send, handle = _process_voice(settings, SPEECH_FIXTURE)

    send.assert_not_awaited()
    handle.assert_awaited_once()
    assert handle.call_args.kwargs["content"] == TRANSCRIPT
    # Voice has no keep option today. Scan the whole tree for copies, even if renamed.
    assert [path for path in settings.data_dir.rglob("*") if not path.is_dir()] == []
