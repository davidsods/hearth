"""HEA-517: a one-line search reminder on routed web turns that did not name the web."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from nanobot.providers.base import LLMResponse

from hearth_nb import app
from hearth_nb.intent_router import TurnIntent, build_turn_route
from hearth_nb.send_turn import media_caption_turn
from hearth_nb.tools import web
from hearth_nb.web_turn_hint import WEB_TURN_HINT, web_turn_hint

FLAG = "HEARTH_NB_WEB_TURN_HINT_ENABLED"
ROUTE = build_turn_route("What's the weather in SF tomorrow?", TurnIntent.WEB_RESEARCH)


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setenv(FLAG, "1")


@pytest.mark.parametrize("prompt", [
    "weather in SF tomorrow",
    "what's the latest macOS release",
    "who won the most recent F1 race",
    "What's the latest news about the Ember Observatory?",
    "Search for who invented the telephone.",
])
def test_hint_on_routed_web_turns_without_a_web_mention(flag_on, prompt):
    assert web_turn_hint(ROUTE, prompt) == WEB_TURN_HINT


@pytest.mark.parametrize("prompt", [
    "Don't search the web, look in my notes only.",
    "What's the weather in SF tomorrow? Look in my notes only.",
    "What's the weather in SF tomorrow? Keep the query local.",
    "What's the weather in SF tomorrow? Wait for my approval first.",
    "What's the weather in SF tomorrow? Do not send anything externally.",
    "What's the weather in SF tomorrow? Ask me first.",
    "What's the weather in SF tomorrow, but only if I approve.",
    "What's the weather in SF tomorrow? Offline only.",
    "Summarize https://hearth-eval-fixture.example/ember",
])
def test_no_hint_when_the_user_ruled_out_or_deferred_the_web(flag_on, prompt):
    assert web_turn_hint(ROUTE, prompt) is None


def test_no_hint_with_a_credential_in_the_text(flag_on):
    from hearth_nb.secret_redaction import register_exact_secret

    register_exact_secret("hearth-synthetic-secret-1234")
    assert web_turn_hint(ROUTE, "weather in SF tomorrow hearth-synthetic-secret-1234") is None
    assert web_turn_hint(ROUTE, "weather in SF tomorrow password=synthetic-placeholder") is None


def test_no_hint_for_other_intents_missing_tool_or_captions(flag_on):
    other = build_turn_route("weather in SF tomorrow", TurnIntent.QUESTION_NO_TOOLS)
    assert web_turn_hint(other, "weather in SF tomorrow") is None
    no_search = ROUTE.__class__(**{**ROUTE.__dict__, "tool_allowlist": ()})
    assert web_turn_hint(no_search, "weather in SF tomorrow") is None
    with media_caption_turn():
        assert web_turn_hint(ROUTE, "weather in SF tomorrow") is None


def test_flag_defaults_on_and_can_be_turned_off(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)
    assert web_turn_hint(ROUTE, "weather in SF tomorrow") == WEB_TURN_HINT
    monkeypatch.setenv(FLAG, "0")
    assert web_turn_hint(ROUTE, "weather in SF tomorrow") is None


@pytest.fixture
def chat_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "hybrid")
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    monkeypatch.setattr(
        "hearth_nb.intent_router_ollama.classify_turn_intent_ollama",
        AsyncMock(return_value=TurnIntent.WEB_RESEARCH),
    )
    search = AsyncMock(side_effect=AssertionError("the hint must never run a search"))
    monkeypatch.setattr(web, "search_web", search)
    provider = AsyncMock(return_value=LLMResponse("It will be sunny."))
    monkeypatch.setattr(app.HearthOllamaProvider, "chat", provider)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream", provider)

    def run(prompt):
        return asyncio.run(app.chat(
            prompt, system_prompt="Answer the user's question.",
            tool_pool=[web.SearchWebTool(), web.ResearchWebPageTool()],
        ))

    return run, provider, search


def _last_user_text(provider):
    first = provider.call_args_list[0]  # a reply without a search is asked once more
    messages = first.kwargs.get("messages") or first.args[0]
    return [m["content"] for m in messages if m["role"] == "user"][-1]


def test_model_sees_the_hint_and_no_search_runs(chat_setup, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    run, provider, search = chat_setup
    run("weather in SF tomorrow")
    message = _last_user_text(provider)
    assert message.endswith(WEB_TURN_HINT)
    assert "Your first action on this request must be a search_web tool call." in message
    assert "even if you think you know the answer" in message
    assert "Wait for the results and base your answer on them." in message
    assert "If they do not verify the answer, say you could not verify it." in message
    search.assert_not_called()


@pytest.mark.parametrize("prompt", [
    "Weather in SF tomorrow? Look in my notes only.",
    "Weather in SF tomorrow? Keep the query local.",
    "Weather in SF tomorrow? password=synthetic-placeholder",
])
def test_model_sees_no_hint_and_no_search_runs_on_private_requests(chat_setup, flag_on, prompt):
    run, provider, search = chat_setup
    run(prompt)
    assert WEB_TURN_HINT not in _last_user_text(provider)
    search.assert_not_called()


def test_model_sees_no_hint_with_the_flag_off(chat_setup, monkeypatch):
    monkeypatch.setenv(FLAG, "0")
    run, provider, _ = chat_setup
    run("weather in SF tomorrow")
    assert WEB_TURN_HINT not in _last_user_text(provider)
