"""HEA-517: a hinted web turn that ends with no search, or on a promise, is asked once more."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb import app
from hearth_nb.intent_router import TurnIntent
from hearth_nb.tools import web
from hearth_nb.web_turn_retry import ANSWER_NOW, SEARCH_NOW, ends_on_promise

FLAG = "HEARTH_NB_WEB_TURN_HINT_ENABLED"
PAGE = (
    "Search results:\n- Ember Observatory News: https://ember.example/news\n"
    "Content from https://ember.example/news:\nThe Ember Observatory reopened on Friday after repairs."
)
NO_ACCESS = LLMResponse("I don't have access to real-time information.")
PROMISE = LLMResponse("I found a result about the Ember Observatory. Let me get more details from that page.")
ANSWER = LLMResponse("The Ember Observatory reopened on Friday after repairs.")


def _search_call():
    return LLMResponse(
        None, [ToolCallRequest("s1", "search_web", {"query": "Ember Observatory news"})], finish_reason="tool_calls",
    )


@pytest.fixture(params=["0", "1"], ids=["browser_off", "browser_on"])
def turn(request, tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "hybrid")
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", request.param)
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    monkeypatch.setattr(
        "hearth_nb.intent_router_ollama.classify_turn_intent_ollama",
        AsyncMock(return_value=TurnIntent.WEB_RESEARCH),
    )
    search = AsyncMock(return_value=PAGE)
    monkeypatch.setattr(web.SearchWebTool, "execute", search)

    def run(replies, prompt="What's the latest news about the Ember Observatory?"):
        sent = []

        async def chat(*args, **kwargs):
            messages = kwargs.get("messages") or args[0]
            sent.append([str(m.get("content")) for m in messages if m["role"] == "user"])
            return replies[min(len(sent), len(replies)) - 1]

        monkeypatch.setattr(app.HearthOllamaProvider, "chat", chat)
        monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream", chat)
        reply = asyncio.run(app.chat(
            prompt, system_prompt="Answer the user's question.",
            tool_pool=[web.SearchWebTool(), web.ResearchWebPageTool()],
        ))
        return str(reply), sent

    return run, search


def test_no_search_is_asked_once_more(turn):
    run, search = turn
    reply, sent = run([NO_ACCESS, _search_call(), ANSWER])
    assert "reopened on Friday" in reply
    assert "real-time" not in reply
    assert search.await_count == 1
    assert sent[1][-1].endswith(SEARCH_NOW)
    # The reminder is only in the request that it was added to.
    assert not any(SEARCH_NOW in text for text in sent[2])


def test_code_never_searches_when_the_model_declines_twice(turn):
    run, search = turn
    _, sent = run([NO_ACCESS])
    assert len(sent) == 2
    search.assert_not_awaited()


def test_a_promise_after_the_results_is_asked_once_more(turn):
    run, search = turn
    reply, sent = run([_search_call(), PROMISE, ANSWER])
    assert "reopened on Friday" in reply
    assert "Let me get" not in reply
    assert len(sent) == 3
    assert sent[2][-1].endswith(ANSWER_NOW)
    assert search.await_count == 1


def test_each_reminder_is_sent_at_most_once(turn):
    run, _ = turn
    _, sent = run([NO_ACCESS, _search_call(), PROMISE])
    assert len(sent) == 4
    _, sent = run([_search_call(), PROMISE, _search_call(), PROMISE])
    assert len(sent) == 4


def test_a_finished_answer_is_not_asked_again(turn):
    run, _ = turn
    _, sent = run([_search_call(), ANSWER])
    assert len(sent) == 2


@pytest.mark.parametrize("second", [
    LLMResponse("provider failed", finish_reason="error"),
    LLMResponse("", finish_reason="stop"),
])
def test_a_failed_retry_keeps_the_first_reply(turn, second):
    run, _ = turn
    reply, _ = run([NO_ACCESS, second])
    assert "real-time information" in reply


@pytest.mark.parametrize("prompt", [
    "Latest news about the Ember Observatory? Look in my notes only.",
    "Latest news about the Ember Observatory? Keep the query local.",
    "Latest news about the Ember Observatory? password=synthetic-placeholder",
    "What does https://ember.example/news say about the Ember Observatory?",
])
def test_a_restricted_request_is_never_asked_again(turn, prompt):
    run, search = turn
    _, sent = run([NO_ACCESS], prompt)
    assert not any(SEARCH_NOW in text for request in sent for text in request)
    search.assert_not_awaited()


def test_no_retry_with_the_flag_off(turn, monkeypatch):
    monkeypatch.setenv(FLAG, "0")
    run, _ = turn
    _, sent = run([NO_ACCESS])
    assert not any(SEARCH_NOW in text for request in sent for text in request)


@pytest.mark.parametrize("text", [
    "I found a search result mentioning the Harbor Bridge closure. Let me get more details from that page.",
    "I'll search for information about the next total solar eclipse.",
    "The forecast is 71°F, but this seems low. Let me try another search to get a more reliable forecast.",
    "I’ll look that up now...",
    "Now I need to open the page:",
])
def test_promises(text):
    assert ends_on_promise(text)


@pytest.mark.parametrize("text", [
    "",
    "It reopened on Friday. Let me know if you want more details.",
    "It reopened on Friday. I'll check again if you like?",
    "Let me search. The observatory reopened on Friday.",
    "I could not verify the answer.",
    "The mayor said: \"I will open the bridge.\"",
    "It reopened on Friday. Would you like me to look for the opening hours?",
])
def test_not_promises(text):
    assert not ends_on_promise(text)
