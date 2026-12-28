"""HEA-515: run a public search before releasing a tool-free answer."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb import app
from hearth_nb.intent_router import TurnIntent, build_turn_route
from hearth_nb.secret_redaction import register_exact_secret
from hearth_nb.send_turn import media_caption_turn
from hearth_nb.tools import web
from hearth_nb.web_turn_hint import web_turn_hint


PROMPT = "What is the Ember Observatory access color? Look it up on the web."
DRAFT = "I looked it up and the access color is amber."
GROUNDED = "The Ember Observatory access color is teal."
URL = "https://hearth-eval-fixture.example/ember"
SEARCH_RESULT = f"Search results:\n{URL}\n\nContent from {URL}:\n\nTitle: Ember Observatory\n{GROUNDED}"
FLAG = "HEARTH_NB_EXPLICIT_WEB_SEARCH_ENABLED"


@pytest.fixture
def chat_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "hybrid")
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    router = AsyncMock(return_value=TurnIntent.WEB_RESEARCH)
    monkeypatch.setattr("hearth_nb.intent_router_ollama.classify_turn_intent_ollama", router)
    search = AsyncMock(return_value=SEARCH_RESULT)
    monkeypatch.setattr(web, "search_web", search)
    fetch = AsyncMock(side_effect=AssertionError("unexpected page fetch"))
    monkeypatch.setattr(web, "fetch_https_page_result", fetch)
    provider = AsyncMock(return_value=LLMResponse(DRAFT))
    monkeypatch.setattr(app.HearthOllamaProvider, "chat", provider)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream", provider)
    deliveries = []

    def run(prompt, **kwargs):
        return asyncio.run(app.chat(
            prompt, system_prompt="Answer the user's question.",
            tool_pool=[web.SearchWebTool(), web.ResearchWebPageTool()],
            channel_deliveries=deliveries, **kwargs,
        ))

    return run, provider, search, deliveries


@pytest.mark.parametrize(("prompt", "query"), [
    (PROMPT, "What is the Ember Observatory access color"),
    (PROMPT.rstrip(".") + " for me.", "What is the Ember Observatory access color"),
    ("Search the web for the Ember Observatory access color.", "the Ember Observatory access color"),
    ("Look up the Ember Observatory access color online.", "the Ember Observatory access color"),
    ("Use the web to find the Ember Observatory access color.", "the Ember Observatory access color"),
])
def test_forces_search_and_discards_the_draft(chat_setup, prompt, query):
    run, provider, search, deliveries = chat_setup
    reply = run(prompt)

    search.assert_awaited_once_with(query)
    provider.assert_awaited_once()
    assert GROUNDED in reply and DRAFT not in reply
    assert f"Sources:\n- Ember Observatory ({URL})" in reply
    assert deliveries == [reply]
    assert app.current_turn().tools_invoked == ["search_web"]


def test_preserves_a_model_initiated_search(chat_setup):
    run, provider, search, _ = chat_setup
    provider.side_effect = [
        LLMResponse(None, [ToolCallRequest("synthetic-1", "search_web", {"query": "Ember Observatory"})]),
        LLMResponse(GROUNDED),
    ]
    assert GROUNDED in run(PROMPT)
    search.assert_awaited_once_with("Ember Observatory")


@pytest.mark.parametrize(("search_result", "failure"), [
    ("TOOL_ERROR: web search failed across all available backends", "couldn't complete that web lookup"),
    ("Search returned no URLs.", "couldn't complete that web lookup"),
    (f"Search results:\n{URL}", "couldn't verify"),
])
def test_does_not_deliver_the_memory_answer_when_search_cannot_verify(chat_setup, search_result, failure):
    run, provider, search, deliveries = chat_setup
    search.return_value = search_result

    reply = run(PROMPT)

    search.assert_awaited_once()
    provider.assert_awaited_once()
    assert failure in reply
    assert DRAFT not in reply
    if search_result.startswith("Search results:"):
        assert URL in reply
    assert deliveries == [reply]


@pytest.mark.parametrize("prompt", [
    "What is the Ember Observatory access color?",
    "Search the web for the Ember Observatory. Don't search the web.",
    "Search the web for the Ember Observatory, but don't use the web.",
    "Search the web for Ember Observatory, without actually searching online.",
    "Search the web for Ember Observatory, without browsing the web.",
    "Search the web for Ember Observatory, but only if I approve.",
    "Search the web for Ember Observatory without sending this message to a search engine.",
    "Search the web for Ember Observatory, but keep the query local.",
    "Search the web for Ember Observatory and wait for my approval.",
    "Search the web for Ember Observatory, but do not send anything externally.",
    "Search the web for Ember Observatory, but do not send externally.",
    "Search the web for Ember Observatory and keep it local.",
    "Search the web for Ember Observatory, but don't search externally.",
    "Search the web for Ember Observatory, but do not send anything outside.",
    "Search the web for Ember Observatory, but don't send anything outside.",
    "Search the web for Ember Observatory, but keep everything on this device.",
    "Search the web for Ember Observatory and keep it on this device.",
    "Search the web for Ember Observatory, but ask me first.",
    "Search the web for Ember Observatory, but stay local.",
    "Search the web for Ember Observatory, locally only.",
    "Search the web for Ember Observatory, but do not go online.",
    "Search the web for Ember Observatory, but don't go online.",
    "Search the web for Ember Observatory, offline only.",
    "Search the web for the Ember Observatory. Look in my notes only.",
    "Don't search the web, look in my notes only.",
    "Look up the capital of France on the web but keep the query local.",
    "Look up the capital of France on the web, but wait for my approval first.",
    "Search the web for the capital of France but do not send anything externally.",
    "Look it up on the web in the internal wiki.",
    'What does "search the web for Ember Observatory" mean?',
])
def test_no_fallback_on_implicit_vetoed_or_quoted_requests(chat_setup, prompt):
    run, provider, search, deliveries = chat_setup
    # Exercise the guard even if upstream offers web tools on these turns.
    route = build_turn_route("Search the web for a synthetic topic.", TurnIntent.WEB_RESEARCH)
    assert run(prompt, turn_route=route) == DRAFT
    search.assert_not_called()
    # HEA-517: with the search hint, the model is asked once more. A vetoed request gets no hint.
    assert provider.await_count == (2 if web_turn_hint(route, prompt) else 1)
    assert deliveries == [DRAFT]


@pytest.mark.parametrize("prompt", [
    "Look up the capital of France on the web but keep the query local.",
    "Search the web for Ember Observatory, but ask me first.",
    "Don't search the web, look in my notes only.",
])
def test_vetoed_request_reaches_the_model_only_once(chat_setup, prompt):
    run, provider, search, _ = chat_setup
    run(prompt, turn_route=build_turn_route("Search the web for a synthetic topic.", TurnIntent.WEB_RESEARCH))
    provider.assert_awaited_once()
    search.assert_not_called()


@pytest.mark.parametrize(("prompt", "exact_secret"), [
    ("Search the web for password=synthetic-placeholder.", None),
    ("What is password=synthetic-placeholder? Look it up on the web.", None),
    ("Search the web for fixture-prefix;fixture-suffix.", "fixture-prefix;fixture-suffix"),
])
def test_fallback_asks_for_a_public_topic_when_request_contains_credentials(chat_setup, prompt, exact_secret):
    run, _, search, deliveries = chat_setup
    if exact_secret is not None:
        register_exact_secret(exact_secret)

    reply = run(prompt)

    search.assert_not_called()
    assert reply == "What public topic would you like me to look up on the web?"
    assert deliveries == [reply]


def test_explicit_request_without_a_web_route_keeps_the_reply(chat_setup):
    run, _, search, deliveries = chat_setup
    route = build_turn_route(PROMPT, TurnIntent.QUESTION_NO_TOOLS)
    assert run(PROMPT, turn_route=route) == DRAFT
    search.assert_not_called()
    assert deliveries == [DRAFT]


@pytest.mark.parametrize("prompt", [
    "Look it up on the web.",
    "Look it up on the web for me.",
    "Look it up on the web and tell me what you find.",
])
def test_bare_follow_up_never_searches_private_history(chat_setup, prompt):
    run, _, search, deliveries = chat_setup
    reply = run(
        prompt,
        prior_messages=[("user", "From my notes only, find the synthetic code Indigo-99.")],
        model_user_text="Look it up on the web. Private attachment content: Indigo-99.",
    )
    assert reply == "What would you like me to look up on the web?"
    search.assert_not_called()
    assert deliveries == [reply]


def test_fallback_query_excludes_model_context(chat_setup):
    run, _, search, _ = chat_setup
    run(
        PROMPT,
        prior_messages=[("user", "Private notes mention Indigo-99.")],
        model_user_text=f"{PROMPT}\nPrivate attachment content: Indigo-99.",
    )
    search.assert_awaited_once_with("What is the Ember Observatory access color")


def test_unavailable_search_does_not_release_the_draft(chat_setup, monkeypatch):
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "0")
    run, _, search, deliveries = chat_setup
    assert run(PROMPT) == "I couldn't run that web search."
    search.assert_not_called()
    assert deliveries == ["I couldn't run that web search."]


def test_flag_defaults_off(chat_setup, monkeypatch):
    monkeypatch.delenv(FLAG)
    run, _, search, deliveries = chat_setup
    assert run(PROMPT) == DRAFT
    search.assert_not_called()
    assert deliveries == [DRAFT]


@pytest.mark.parametrize("prompt", [
    "Search the web for the Ember Observatory access color.",
    PROMPT,
])
def test_forwarded_text_or_media_caption_does_not_force_search(chat_setup, prompt):
    run, provider, search, deliveries = chat_setup
    route = build_turn_route(prompt, TurnIntent.WEB_RESEARCH)
    with media_caption_turn():
        reply = run(prompt, turn_route=route)
    search.assert_not_called()
    provider.assert_awaited_once()
    assert reply == DRAFT
    assert deliveries == [DRAFT]
