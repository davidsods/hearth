"""Hermetic hearth-nb chat: fake Ollama, loopback only, no ~/.nanobot."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.app import TOOL_TURN_TEMPERATURE, chat, current_turn, load_settings
from hearth_nb.prompts.loader import load_system_prompt_template
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "pong"}]))
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def ollama_url(fake_ollama: FakeOllamaServer) -> str:
    return fake_ollama.base_url


def _use_tmp_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
    for name in (
        "HEARTH_OLLAMA_NUM_CTX",
        "HEARTH_OLLAMA_KEEP_ALIVE",
        "HEARTH_OLLAMA_MODEL",
        "HEARTH_INSTALL_RAM_GB",
    ):
        monkeypatch.delenv(name, raising=False)
    return home


@pytest.mark.parametrize("model", ["llama3.2", "gpt-oss:20b"])
def test_chat_turn_sends_main_ollama_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
    ollama_url: str,
    model: str,
) -> None:
    # 48 GiB is the eval Mac. Installer tier is 32768; the daemon records that
    # num_ctx and does not send max_tokens. keep_alive is the settings default.
    home = _use_tmp_home(monkeypatch, tmp_path, ollama_url)
    monkeypatch.setenv("HEARTH_INSTALL_RAM_GB", "48")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", model)
    assert asyncio.run(chat("Say hi")) == "pong"
    body = fake_ollama.state.chat_requests[0]
    assert body["model"] == model
    assert body["temperature"] == TOOL_TURN_TEMPERATURE == 0.2
    assert "max_tokens" not in body
    assert "max_completion_tokens" not in body
    assert body["keep_alive"] == "30m"
    assert body["options"]["num_ctx"] == 32768
    assert "tools" not in body
    msgs = body.get("messages") or []
    system = next(m["content"] for m in msgs if m.get("role") == "system")
    assert "You are Hearth, a private personal assistant" in system
    assert load_system_prompt_template().splitlines()[0] in system
    assert "Tool Usage Notes" not in system
    assert current_turn() is not None and current_turn().tools_offered == []
    assert not (home / ".nanobot").exists()
    assert (tmp_path / "data" / "nb").is_dir()


def test_chat_sends_correction_guidance_with_prior_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    _use_tmp_home(monkeypatch, tmp_path, fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
    question = "How many centimeters are in two meters?"
    previous_reply = "Two meters is 20 centimeters."
    correction = "That conversion is wrong."
    corrected_reply = (
        "I said 20 centimeters by mistake. There are 100 centimeters in a meter, "
        "so two meters is 200 centimeters."
    )

    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": previous_reply}]))
    assert asyncio.run(chat(question)) == previous_reply
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": corrected_reply}]))
    assert asyncio.run(chat(correction)) == corrected_reply
    turn = current_turn()
    assert turn is not None and turn.tools_invoked == []

    messages = fake_ollama.state.chat_requests[-1]["messages"]
    assert [(message["role"], message["content"]) for message in messages[-3:]] == [
        ("user", question),
        ("assistant", previous_reply),
        ("user", correction),
    ]
    guidance = next(message["content"] for message in messages if message["role"] == "system")
    assert "acknowledge the mistake once" in guidance
    assert "A correction alone does not authorize retrying an action" in guidance


def test_gpt_oss_default_reasoning_effort_on_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ollama_url: str, fake_ollama: FakeOllamaServer
) -> None:
    _use_tmp_home(monkeypatch, tmp_path, ollama_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "gpt-oss:20b")
    monkeypatch.delenv("HEARTH_OLLAMA_REASONING_EFFORT", raising=False)
    asyncio.run(chat("ping"))
    body = fake_ollama.state.chat_requests[0]
    assert body.get("reasoning_effort") == "low"


def test_qwen4_default_reasoning_effort_none_on_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ollama_url: str, fake_ollama: FakeOllamaServer
) -> None:
    _use_tmp_home(monkeypatch, tmp_path, ollama_url)
    monkeypatch.setenv("HEARTH_INSTALL_RAM_GB", "48")
    monkeypatch.delenv("HEARTH_OLLAMA_MODEL", raising=False)
    monkeypatch.delenv("HEARTH_OLLAMA_REASONING_EFFORT", raising=False)
    asyncio.run(chat("ping"))
    body = fake_ollama.state.chat_requests[0]
    assert body.get("model") == "qwen4:35b-a3b"
    assert body.get("reasoning_effort") == "none"


def test_nanbeige_default_reasoning_effort_none_on_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ollama_url: str, fake_ollama: FakeOllamaServer
) -> None:
    _use_tmp_home(monkeypatch, tmp_path, ollama_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "nanbeige/Nanbeige4.3-3B:q6_k")
    monkeypatch.delenv("HEARTH_OLLAMA_REASONING_EFFORT", raising=False)
    asyncio.run(chat("ping"))
    body = fake_ollama.state.chat_requests[0]
    assert body.get("reasoning_effort") == "none"


def test_explicit_num_ctx_overrides_ram_tier(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_INSTALL_RAM_GB", "48")
    monkeypatch.setenv("HEARTH_OLLAMA_NUM_CTX", "8192")
    settings = load_settings()
    assert settings.ollama_num_ctx == 8192
    assert settings.ollama_keep_alive == "30m"
    assert settings.intent_router_mode == "hybrid"


def test_non_loopback_base_url_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    for url in ("https://api.openai.com/v1", "http://192.168.1.5:11434/v1", "http://10.0.0.2:11434/v1"):
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", url)
        with pytest.raises(ValueError, match="loopback"):
            load_settings()


def test_nothing_created_under_nanobot_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ollama_url: str
) -> None:
    home = _use_tmp_home(monkeypatch, tmp_path, ollama_url)
    asyncio.run(chat("hello"))
    assert not (home / ".nanobot").exists()
