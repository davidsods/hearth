"""HEA-246: plain-text help turns identify as Hearth and never reach the model."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.app import chat, load_settings
from hearth_nb.capabilities_help import (
    build_capabilities_help_reply,
    user_message_requests_capabilities_help,
)
from hearth_nb.documents.pipeline import deliver_inbound_document_turn
from hearth_nb.documents.types import InboundDocument
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

_LEAKY_REPLY = "I am llama3.2, a Meta model served by Ollama."


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


_FLAGS = (
    "HEARTH_WEB_RESEARCH_ENABLED",
    "HEARTH_NB_REMINDERS_ENABLED",
    "HEARTH_NB_SKILLS_ENABLED",
    "HEARTH_NB_FILE_SEARCH_ENABLED",
    "HEARTH_NB_CALENDAR_READ_ENABLED",
)


@pytest.fixture(autouse=True)
def default_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _FLAGS:
        monkeypatch.delenv(name, raising=False)


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")


@pytest.mark.parametrize(
    "user_text",
    [
        "What can you do?",
        "help",
        "what are you able to help me with?",
        "What can you help me with?",
    ],
)
def test_help_turn_replies_as_hearth_without_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
    user_text: str,
) -> None:
    _env(monkeypatch, tmp_path, fake_ollama.base_url)
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": _LEAKY_REPLY}]))

    reply = asyncio.run(chat(user_text, settings=load_settings()))

    assert reply == build_capabilities_help_reply(web_research_enabled=True)
    assert reply.startswith("I'm Hearth")
    lower = reply.lower()
    for name in ("llama", "ollama", "gpt", "qwen", "nanobot", "openai", "meta "):
        assert name not in lower
    assert fake_ollama.state.chat_requests == []


@pytest.mark.parametrize(
    "user_text",
    [
        "what are you able to help me with on my taxes?",
        "What can you help me with for dinner tonight?",
        "can you help me with this email?",
    ],
)
def test_task_help_is_not_a_capabilities_turn(user_text: str) -> None:
    assert not user_message_requests_capabilities_help(user_text)


def test_help_turn_with_web_research_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _env(monkeypatch, tmp_path, fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "0")

    reply = asyncio.run(chat("help", settings=load_settings()))

    assert reply.startswith("I'm Hearth")
    assert "web" not in reply.lower()
    assert fake_ollama.state.chat_requests == []


def test_help_sent_with_document_goes_to_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _env(monkeypatch, tmp_path, fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    path = tmp_path / "brief.txt"
    path.write_text("The project budget is 42 dollars.", encoding="utf-8")
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "A budget note."}]))
    document = InboundDocument(
        filename="brief.txt",
        file_key="brief",
        path=path,
        declared_bytes=path.stat().st_size,
    )

    asyncio.run(
        deliver_inbound_document_turn(load_settings(), "hea246-doc", "help", document)
    )

    assert fake_ollama.state.chat_requests
    assert "DOCUMENT_START" in str(fake_ollama.state.chat_requests[-1]["messages"])


@pytest.mark.parametrize("enabled", [True, False])
def test_help_lists_follow_flags(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    for name in _FLAGS:
        monkeypatch.setenv(name, "1" if enabled else "0")

    reply = build_capabilities_help_reply(web_research_enabled=enabled)
    on, _, not_yet = reply.partition("Not yet:")

    for text in (
        "Set and manage reminders",
        "custom skills",
        "Search files",
        "public web",
        "macOS Calendar",
    ):
        assert (text in on) is enabled
    assert ("• Reminders" in not_yet) is not enabled
    assert ("find a file" in reply) is enabled
