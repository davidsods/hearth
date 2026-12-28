"""HEA-660: the router model's answer is used, is the same every time, and can't drop a direct search."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from hearth_nb import intent_router_ollama as router
from hearth_nb.intent_router import TurnIntent, resolve_turn_route


def _route(monkeypatch, text: str, model_says: TurnIntent | None) -> TurnIntent:
    async def classify(*_args, **_kwargs):
        return model_says

    monkeypatch.setattr(router, "classify_turn_intent_ollama", classify)
    settings = SimpleNamespace(intent_router_mode="hybrid", ollama_model="fake")
    return asyncio.run(resolve_turn_route(text, settings)).turn_intent


@pytest.mark.parametrize("text", [
    "Search for who invented the telephone.",
    "Please search for hiking trails near Lake Tahoe",
    "Can you search for vegan restaurants in Portland?",
    "Hey Hearth, search for a good banana bread recipe",
    "Could you please search for a quiet dishwasher for me?",
])
def test_the_model_cannot_drop_a_direct_search(monkeypatch, text):
    assert _route(monkeypatch, text, TurnIntent.QUESTION_NO_TOOLS) == TurnIntent.WEB_RESEARCH


@pytest.mark.parametrize("text", [
    "Search for the lease in my notes",
    "Search for the budget in our chat",
    "Search for the dentist in my email",
    "Search for the password I saved",
    "Search for the wifi password",
    "Search for the API key for the weather service",
    "Search for my passport number",
    "Search for what I told you about the car",
    "Search for the parking rules in the employee handbook",
    "Search for this phrase: quarterly budget",
    "Search for used cars. Actually, don't search for used cars.",
    "Search for who invented the telephone, but don't use the web",
    "Search for who invented the telephone without the web",
    "Search for flights to Oslo. Keep the query local.",
    "Search for flights to Oslo, but wait for my approval",
    "Search for flights to Oslo after you ask Sam",
    "I had to search for a parking spot for an hour",
    'What does "search for meaning" mean?',
])
def test_other_searches_are_still_the_models_decision(monkeypatch, text):
    assert _route(monkeypatch, text, TurnIntent.QUESTION_NO_TOOLS) != TurnIntent.WEB_RESEARCH


def _ask(model: str, answer: str) -> tuple[TurnIntent | None, list[dict]]:
    """The intent read from the router model's answer, and what was sent to Ollama."""
    sent: list[dict] = []

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/show":
            return httpx.Response(200, json={"parameters": ""})
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": answer}})

    async def run():
        settings = SimpleNamespace(
            ollama_base_url="http://127.0.0.1:9/v1", ollama_model=model, ollama_num_ctx=4096, intent_router_timeout_sec=5,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            return await router.classify_turn_intent_ollama("Is the library open today?", settings, client=client)

    return asyncio.run(run()), sent


MODELS = ["qwen4:35b-a3b", "nanbeige/Nanbeige4.3-3B:q6_k"]


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize(("answer", "intent"), [
    ('{"intent": "web_research"}', TurnIntent.WEB_RESEARCH),
    ('{"intent":"question_no_tools"}', TurnIntent.QUESTION_NO_TOOLS),
    ('{"intent": "web_research", "confidence": 0.9}', TurnIntent.WEB_RESEARCH),
    ('{"intent": "web_research", "confidence": 0.5}', None),
    ('{"intent": "web_research", "confidence": 0}', None),
])
def test_only_a_stated_low_confidence_discards_the_answer(model, answer, intent):
    assert _ask(model, answer)[0] == intent


@pytest.mark.parametrize("model", MODELS)
def test_the_same_question_gets_the_same_route(model):
    sent = _ask(model, '{"intent": "web_research"}')[1]
    assert sent and all(body["options"]["temperature"] == 0 for body in sent)
