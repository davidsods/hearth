"""HEA-253 fix 2: a PDF travel follow-up keeps the route the document gives."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from nanobot.providers.base import LLMResponse

from document_fixtures import build_text_pdf
from hearth_nb.documents.travel_route import restore_travel_route

BODY = "Plan to drive to Yosemite via highway 120; allow about four hours."
QUESTION = "Using the attached PDF, how long does the document say the drive to Yosemite takes?"


@pytest.mark.parametrize(
    "model_reply",
    [
        # Both shapes seen from gpt-oss:20b: route dropped, or written with U+202F.
        "The document says the drive to Yosemite takes about four hours.",
        "The document says the drive to Yosemite takes about four hours, via highway 120.",
    ],
)
def test_pdf_followup_reply_names_the_documents_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model_reply: str
) -> None:
    from hearth_nb.app import HearthOllamaProvider, chat, load_settings
    from hearth_nb.documents.pipeline import deliver_inbound_document_turn
    from hearth_nb.documents.types import InboundDocument

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    settings = load_settings()
    path = tmp_path / "outing.pdf"
    path.write_bytes(build_text_pdf([BODY]))
    prompts: list[str] = []

    async def respond(self, messages, tools=None, **kwargs):
        prompts.append(messages[-1]["content"])
        return LLMResponse(content=model_reply, finish_reason="stop")

    monkeypatch.setattr(HearthOllamaProvider, "chat", respond)
    monkeypatch.setattr(HearthOllamaProvider, "chat_stream", respond)

    async def run() -> str:
        await deliver_inbound_document_turn(
            settings,
            "outing",
            "Trip plan",
            InboundDocument(filename=path.name, file_key="outing", path=path),
        )
        return await chat(QUESTION, settings=settings, chat_id="outing")

    reply = asyncio.run(run())
    assert BODY in prompts[-1]
    assert "four hours" in reply
    assert reply.count("highway 120") == 1


@pytest.mark.parametrize(
    ("question", "reply", "excerpt"),
    [
        ("What time do we leave?", "Allow about four hours.", BODY),
        (QUESTION, "The file does not say.", BODY),
        (QUESTION, "About six hours.", BODY),
        (QUESTION, "About four hours via Route 140.", BODY),
        (QUESTION, "About four hours.", "Avoid highway 120; allow four hours."),
        (QUESTION, "About four hours.", "Highway 120 or highway 140: four hours."),
        (QUESTION, "About four hours.", "Take highway 120. Allow four hours."),
        (QUESTION, "About four hours.", "Via highway 120 four hours\nby bus six hours"),
        (QUESTION, "About four hours.", "Go via https://evil.example in four hours."),
    ],
)
def test_route_is_not_added_when_the_pairing_is_unclear(
    question: str, reply: str, excerpt: str
) -> None:
    assert restore_travel_route(reply, user_text=question, excerpt=excerpt) == reply
