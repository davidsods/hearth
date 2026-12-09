"""HEA-125: stored document must not hijack unrelated turns after an upload.

Regression for legacy ``hearth_daemon`` behavior where broad follow-up heuristics
reattached the stored excerpt on capabilities, greeting, and math turns.
Hermetic ``asyncio.run`` paths with ``HEARTH_NB_DOCUMENT_QA_ENABLED`` only.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from hearth_nb.app import chat, load_settings
from hearth_nb.documents import prompt as prompt_mod
from hearth_nb.documents.pipeline import deliver_inbound_document_turn
from hearth_nb.documents.types import InboundDocument
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

_STORED_BODY = "The project budget is 42 dollars. Owner is Sam."

# HEA-246: help turns are answered without the model.
_HELP_TURN = (
    "What can you do?",
    "I can search files, remember preferences, and read documents.",
)

_MODEL_TURNS: tuple[tuple[str, str], ...] = (
    ("Hello!", "Hello! How can I help?"),
    ("15% of 84", "12.6"),
)

_UNRELATED_TURNS = (_HELP_TURN, *_MODEL_TURNS)

_DOC_HIJACK_REPLY = (
    "I could not find it in the part I read. The document does not mention that."
)

_FALSE_MISS_MARKERS = (
    "could not find it in the part i read",
    "could not find the answer in the part i read",
)


def _settings_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_DOC_FOLLOWUP_ENABLED", raising=False)
    for name in (
        "HEARTH_OLLAMA_NUM_CTX",
        "HEARTH_INSTALL_RAM_GB",
        "HEARTH_WEB_RESEARCH_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)


def _combined_user_prompt(fake_ollama: FakeOllamaServer) -> str:
    messages = fake_ollama.state.chat_requests[-1]["messages"]
    return "\n\n".join(
        str(m["content"]) for m in messages if m.get("role") == "user"
    )


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


async def _ingest_brief(
    settings: object,
    tmp_path: Path,
    fake_ollama: FakeOllamaServer,
    chat_id: str,
) -> None:
    path = tmp_path / "brief.txt"
    path.write_text(_STORED_BODY, encoding="utf-8")
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "ack"}]))
    await deliver_inbound_document_turn(
        settings,  # type: ignore[arg-type]
        chat_id,
        "Reply with exactly: ack",
        InboundDocument(
            filename="brief.txt",
            file_key="brief",
            path=path,
            declared_bytes=path.stat().st_size,
        ),
    )


def _assert_not_hijacked(reply: str) -> None:
    assert "I read brief.txt" not in reply
    low = reply.lower()
    assert not any(marker in low for marker in _FALSE_MISS_MARKERS)


def test_help_turn_after_document_skips_model_and_excerpt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    chat_id = "hea125-help"

    async def _run() -> tuple[int, str]:
        await _ingest_brief(settings, tmp_path, fake_ollama, chat_id)
        ingest_requests = len(fake_ollama.state.chat_requests)
        reply = await chat(_HELP_TURN[0], settings=settings, chat_id=chat_id)
        return ingest_requests, reply

    ingest_requests, reply = asyncio.run(_run())
    assert len(fake_ollama.state.chat_requests) == ingest_requests
    assert _STORED_BODY not in reply
    _assert_not_hijacked(reply)


@pytest.mark.parametrize("user_text,model_reply", _MODEL_TURNS)
def test_unrelated_turn_after_document_does_not_attach_excerpt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
    user_text: str,
    model_reply: str,
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    chat_id = f"hea125-unrelated-{abs(hash(user_text)) % 10_000}"

    async def _run() -> str:
        await _ingest_brief(settings, tmp_path, fake_ollama, chat_id)
        fake_ollama.state.set_chat_script(
            ChatScript(replies=[{"content": model_reply}])
        )
        return await chat(user_text, settings=settings, chat_id=chat_id)

    reply = asyncio.run(_run())
    if user_text.strip().lower().startswith("hello"):
        assert re.search(r"(?i)\b(hi|hello|hey)\b", reply)
    else:
        assert "DOCUMENT_START" not in _combined_user_prompt(fake_ollama)
    _assert_not_hijacked(reply)


@pytest.mark.parametrize("user_text,model_reply", _UNRELATED_TURNS)
def test_should_attach_stored_document_rejects_unrelated_after_upload(
    user_text: str,
    model_reply: str,
) -> None:
    del model_reply  # prompt gate only
    stored = (_STORED_BODY,)
    assert not prompt_mod.should_attach_stored_document(
        user_text,
        just_ingested=False,
        stored_segments=stored,
    )


def test_document_about_question_still_attaches_after_unrelated_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    chat_id = "hea125-followup"

    async def _run() -> str:
        await _ingest_brief(settings, tmp_path, fake_ollama, chat_id)
        for user_text, model_reply in _UNRELATED_TURNS:
            fake_ollama.state.set_chat_script(
                ChatScript(replies=[{"content": model_reply}])
            )
            await chat(user_text, settings=settings, chat_id=chat_id)
        fake_ollama.state.set_chat_script(
            ChatScript(
                replies=[
                    {
                        "content": "The budget is 42 dollars according to the file."
                    }
                ]
            )
        )
        return await chat(
            "What does it say about the budget?",
            settings=settings,
            chat_id=chat_id,
        )

    reply = asyncio.run(_run())
    combined = _combined_user_prompt(fake_ollama)
    excerpt = prompt_mod.excerpt_from_rendered_document(combined)
    assert excerpt is not None
    assert "42" in excerpt
    assert "DOCUMENT_START" in combined
    assert "I read brief.txt" in reply
    assert "42" in reply


def test_poisoned_model_reply_without_attachment_is_not_asserted_as_miss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    """Unrelated turns must not send the honest-miss instruction into the model."""
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    chat_id = "hea125-poison"

    async def _run() -> None:
        await _ingest_brief(settings, tmp_path, fake_ollama, chat_id)
        fake_ollama.state.set_chat_script(
            ChatScript(replies=[{"content": _DOC_HIJACK_REPLY}])
        )
        await chat("Hello!", settings=settings, chat_id=chat_id)

    asyncio.run(_run())
    combined = _combined_user_prompt(fake_ollama)
    assert "could not find it in the part you read" not in combined.lower()