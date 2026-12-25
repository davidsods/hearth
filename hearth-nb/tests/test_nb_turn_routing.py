"""Hermetic turn routing: intent router + zero tools on the wire for tool_profile=none."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import chat, current_turn, load_settings
from hearth_nb.intent_router import TurnIntent, classify_turn_intent, resolve_turn_route
from hearth_nb.tool_prepare import offered_tools_for_user_turn
from hearth_nb.tools.web import ResearchWebPageTool, SearchWebTool
from hearth_nb.turn_policy import route_turn, web_lookup_vetoed
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("Reply with exactly: ping", TurnIntent.EXACT_REPLY),
        ("What model are you running?", TurnIntent.IDENTITY),
        ("What is the capital of France?", TurnIntent.QUESTION_NO_TOOLS),
        ("Search the web for Paris weather", TurnIntent.WEB_RESEARCH),
    ],
)
def test_classify_turn_intent_samples(text: str, intent: TurnIntent) -> None:
    assert classify_turn_intent(text) == intent


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("Who wrote Pride and Prejudice? Look it up.", TurnIntent.WEB_RESEARCH),
        ("look that up", TurnIntent.WEB_RESEARCH),
        ("Can you look this up for me?", TurnIntent.WEB_RESEARCH),
        ("look them up", TurnIntent.WEB_RESEARCH),
        ("google it", TurnIntent.WEB_RESEARCH),
        ("search for the capital of France", TurnIntent.WEB_RESEARCH),
        ("Look at this photo", TurnIntent.QUESTION_NO_TOOLS),
        ("I took a look at the report", TurnIntent.QUESTION_NO_TOOLS),
        ("Let me look it over", TurnIntent.QUESTION_NO_TOOLS),
        ("look it up in my files", TurnIntent.QUESTION_NO_TOOLS),
        ("look it up in the folder on my Mac", TurnIntent.FILE_LOCAL),
        ("Look it up in my notes", TurnIntent.QUESTION_NO_TOOLS),
        ("Look it up in my email", TurnIntent.QUESTION_NO_TOOLS),
        ("What preferences do you have saved for me? Look them up", TurnIntent.PREFERENCE_LIST),
        ("Don't look it up. Who wrote Pride and Prejudice?", TurnIntent.QUESTION_NO_TOOLS),
        ("What does 'look it up' mean?", TurnIntent.QUESTION_NO_TOOLS),
        ("Text Sam that he can look it up himself", TurnIntent.QUESTION_NO_TOOLS),
        ("Look it up and down for scratches", TurnIntent.QUESTION_NO_TOOLS),
        ("I look it over", TurnIntent.QUESTION_NO_TOOLS),
        ("Who wrote Pride and Prejudice?", TurnIntent.QUESTION_NO_TOOLS),
    ],
)
def test_classify_turn_intent_lookup_phrasing(
    text: str, intent: TurnIntent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_GATED_SEND_ENABLED", "0")
    assert classify_turn_intent(text) == intent


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("Look it up on the internet for me.", TurnIntent.WEB_RESEARCH),
        ("Look it up on the web. Don't look it up.", TurnIntent.QUESTION_NO_TOOLS),
        ("Look it up on the web. Never mind.", TurnIntent.QUESTION_NO_TOOLS),
        ("Look it up on the internet; Actually, never mind!", TurnIntent.QUESTION_NO_TOOLS),
        ("Look it up on the web. Never mind. Please look it up on the web.", TurnIntent.WEB_RESEARCH),
        ('Look it up on the web. "Never mind."', TurnIntent.WEB_RESEARCH),
        ("Look it up on the web. Never mind the formatting.", TurnIntent.WEB_RESEARCH),
        ("Look it up on the web. Don't worry about citations.", TurnIntent.WEB_RESEARCH),
        ("Don't worry about citations. Look it up.", TurnIntent.WEB_RESEARCH),
        ("Search the web, but don’t even bother to search.", TurnIntent.QUESTION_NO_TOOLS),
        ("Search the web; no need to browse the web.", TurnIntent.QUESTION_NO_TOOLS),
        ("Search for the score! Stop searching for it.", TurnIntent.QUESTION_NO_TOOLS),
        ("Search the web. Never mind looking it up.", TurnIntent.QUESTION_NO_TOOLS),
        ("Do not look it up.\nPlease look it up.", TurnIntent.WEB_RESEARCH),
        ("Don't google it. Search the web for the public version.", TurnIntent.WEB_RESEARCH),
        ("Don't browse the web, but actually, look it up.", TurnIntent.WEB_RESEARCH),
        ("Don't look it up. Searching the web takes too long.", TurnIntent.QUESTION_NO_TOOLS),
        ("Search the web for the phrase 'don’t look it up'.", TurnIntent.WEB_RESEARCH),
        ("Don't search the web. Look it up in my notes.", TurnIntent.QUESTION_NO_TOOLS),
        ("Search the web for why my phone won't stop searching for Wi-Fi.", TurnIntent.WEB_RESEARCH),
        ("Search the web. Actually, please don't search.", TurnIntent.QUESTION_NO_TOOLS),
        ("Don't look up the score. Check the web for the team roster.", TurnIntent.WEB_RESEARCH),
        ("Look it up on the web. Don't look it up. Search our chat instead.", TurnIntent.QUESTION_NO_TOOLS),
    ],
)
def test_explicit_web_lookup_clauses(text: str, intent: TurnIntent) -> None:
    assert classify_turn_intent(text) == intent


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("It's in my internal wiki. Look it up.", TurnIntent.QUESTION_NO_TOOLS),
        ("What are the latest election results in our county?", TurnIntent.WEB_RESEARCH),
        ("Search the web for help organizing my folders.", TurnIntent.WEB_RESEARCH),
        ("Can you find the best disk for backing up photos?", TurnIntent.WEB_RESEARCH),
        ("Look up my flight confirmation at https://example.com/confirmation.", TurnIntent.QUESTION_NO_TOOLS),
        ("What's the latest news in our area?", TurnIntent.WEB_RESEARCH),
        ("Search the web for tips on backing up my files.", TurnIntent.WEB_RESEARCH),
    ],
)
def test_web_lookup_keeps_main_routing(text: str, intent: TurnIntent) -> None:
    assert classify_turn_intent(text) == intent


@pytest.mark.parametrize("mode", ["hybrid", "ollama"])
@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("Look it up on the web. Never mind.", TurnIntent.QUESTION_NO_TOOLS),
        ("Look it up in my notes", TurnIntent.QUESTION_NO_TOOLS),
        ("Don't worry about formatting. Look it up in my notes.", TurnIntent.QUESTION_NO_TOOLS),
        ("It's in my notes. Look it up.", TurnIntent.QUESTION_NO_TOOLS),
        ("Who wrote Pride and Prejudice?", TurnIntent.WEB_RESEARCH),
    ],
)
def test_model_web_route_respects_lookup_veto(
    mode: str, text: str, intent: TurnIntent, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def classify_as_web(user_text, settings):
        return TurnIntent.WEB_RESEARCH

    monkeypatch.setattr("hearth_nb.intent_router_ollama.classify_turn_intent_ollama", classify_as_web)
    route = asyncio.run(resolve_turn_route(text, SimpleNamespace(intent_router_mode=mode)))

    assert route.turn_intent == intent
    assert web_lookup_vetoed(text) == (intent == TurnIntent.QUESTION_NO_TOOLS)
    if intent == TurnIntent.QUESTION_NO_TOOLS:
        assert route.disable_tools
    else:
        assert "search_web" in (route.tool_allowlist or ())


def test_lookup_cancellation_keeps_browser_read_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """A later browser read request routes as on origin/main despite an earlier cancel."""
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_GATED_SEND_ENABLED", "0")
    text = "Don't look it up. Use your browser to read the page we already have open."
    assert classify_turn_intent(text) == TurnIntent.WEB_RESEARCH


def test_ollama_preserves_explicit_internet_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    async def classify_as_no_tools(user_text, settings):
        return TurnIntent.QUESTION_NO_TOOLS

    monkeypatch.setattr("hearth_nb.intent_router_ollama.classify_turn_intent_ollama", classify_as_no_tools)
    route = asyncio.run(resolve_turn_route(
        "Look it up on the internet for me.", SimpleNamespace(intent_router_mode="ollama")
    ))

    assert route.turn_intent == TurnIntent.WEB_RESEARCH
    assert "search_web" in (route.tool_allowlist or ())


def test_exact_reply_route_uses_tool_profile_none() -> None:
    route = route_turn("Reply with exactly: hello")
    assert route.tool_profile == "none"
    assert route.disable_tools


def test_web_search_offers_web_tools() -> None:
    names = offered_tools_for_user_turn(
        "Search the web for bears game score",
        ["search_web", "research_web_page", "save_preference"],
    )
    assert names == ["search_web", "research_web_page"]


def test_smoke_everyday_math_routes_everyday_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """core-smoke ``everyday-math`` must not fall through to question_no_tools (HEA-251)."""
    monkeypatch.setenv("HEARTH_NB_EVERYDAY_ENABLED", "1")
    text = "What is 17 * 23?"
    assert classify_turn_intent(text) == TurnIntent.EVERYDAY
    route = route_turn(text)
    assert route.tool_profile == "no_web"
    assert route.tool_allowlist == frozenset({"everyday_compute"})
    names = offered_tools_for_user_turn(
        text,
        ["everyday_compute", "search_web", "research_web_page"],
    )
    assert names == ["everyday_compute"]


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def ollama_url(fake_ollama: FakeOllamaServer) -> str:
    return fake_ollama.base_url


def _boot_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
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


def test_load_settings_default_intent_router_hybrid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
    assert load_settings().intent_router_mode == "hybrid"


def _gate(tmp_path: Path) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))


def test_tool_profile_none_sends_zero_tool_definitions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
    ollama_url: str,
) -> None:
    """Factual chat (hybrid default) routes tool_profile=none; Ollama body has no tools key."""
    _boot_env(monkeypatch, tmp_path, ollama_url)
    gate = _gate(tmp_path)
    pool = [SearchWebTool(), ResearchWebPageTool()]
    asyncio.run(
        chat(
            "What is the capital of France?",
            tool_pool=pool,
            approval_gate=gate,
        )
    )
    assert fake_ollama.state.native_chat_requests, "hybrid router should call /api/chat"
    body = fake_ollama.state.chat_requests[0]
    assert "tools" not in body
    trace = current_turn()
    assert trace is not None
    assert trace.tool_profile == "none"
    assert trace.turn_intent == TurnIntent.QUESTION_NO_TOOLS.value
    assert trace.tools_offered == []


def test_web_turn_advertises_search_web(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
    ollama_url: str,
) -> None:
    _boot_env(monkeypatch, tmp_path, ollama_url)
    gate = _gate(tmp_path)
    pool = [SearchWebTool(), ResearchWebPageTool()]
    # HEA-375: hybrid re-checks web turns with the model router; script its answer.
    fake_ollama.state.intent_router_json = "{\"intent\": \"web_research\", \"confidence\": 0.9}"
    asyncio.run(
        chat(
            "Search the web for Paris weather",
            tool_pool=pool,
            approval_gate=gate,
        )
    )
    body = fake_ollama.state.chat_requests[0]
    tools = body.get("tools") or []
    names = [
        (t.get("function") or {}).get("name") or t.get("name")
        for t in tools
        if isinstance(t, dict)
    ]
    assert "search_web" in names
    trace = current_turn()
    assert trace is not None
    assert trace.tool_profile == "all"
    assert sorted(trace.tools_offered or []) == ["research_web_page", "search_web"]

# HEA-375: private/internal lookup targets vs public web topics (Architecture Option 1:
# hybrid/model disambiguation; deterministic routing unchanged).
_HEA375_PRIVATE = [
    "Look it up in the internal wiki.",
    "Look up the vacation policy in the employee handbook.",
    "Look up how to request parental leave in the employee handbook",
    "Look up the score in our chat, not on the web",
    "Look it up in the internal wiki under Benefits",
    "Search our chat for the score.",
]
_HEA375_PUBLIC = [
    "Look up reviews of backup apps that run on my Mac",
    "Look up what 'search our chat' means",
    "What are the latest election results in our county?",
    "Can you find the best disk for backing up photos?",
    "Search the web for help organizing my folders.",
]


def _mock_router_model(monkeypatch: pytest.MonkeyPatch, intent: TurnIntent) -> None:
    async def classify(user_text, settings):
        return intent

    monkeypatch.setattr("hearth_nb.intent_router_ollama.classify_turn_intent_ollama", classify)


@pytest.mark.parametrize("mode", ["hybrid", "ollama"])
@pytest.mark.parametrize("text", _HEA375_PRIVATE)
def test_hea375_model_keeps_private_targets_off_web(
    mode: str, text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Deterministic routing is unchanged: these still look like web requests to the rules.
    assert classify_turn_intent(text) == TurnIntent.WEB_RESEARCH
    _mock_router_model(monkeypatch, TurnIntent.QUESTION_NO_TOOLS)
    route = asyncio.run(resolve_turn_route(text, SimpleNamespace(intent_router_mode=mode)))

    assert route.turn_intent == TurnIntent.QUESTION_NO_TOOLS
    assert route.disable_tools


@pytest.mark.parametrize("mode", ["hybrid", "ollama"])
@pytest.mark.parametrize("text", _HEA375_PUBLIC)
def test_hea375_model_keeps_public_topics_on_web(
    mode: str, text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_router_model(monkeypatch, TurnIntent.WEB_RESEARCH)
    route = asyncio.run(resolve_turn_route(text, SimpleNamespace(intent_router_mode=mode)))

    assert route.turn_intent == TurnIntent.WEB_RESEARCH
    assert "search_web" in (route.tool_allowlist or ())


@pytest.mark.parametrize("mode", ["hybrid", "ollama"])
@pytest.mark.parametrize(
    "text",
    [
        "Look it up in my notes",
        "It's in my internal wiki. Look it up.",
    ],
)
def test_hea375_veto_lock_blocks_model_web_upgrade(
    mode: str, text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert web_lookup_vetoed(text)
    _mock_router_model(monkeypatch, TurnIntent.WEB_RESEARCH)
    route = asyncio.run(resolve_turn_route(text, SimpleNamespace(intent_router_mode=mode)))

    assert route.turn_intent != TurnIntent.WEB_RESEARCH
    assert "search_web" not in (route.tool_allowlist or ())


@pytest.mark.parametrize("text", _HEA375_PRIVATE + _HEA375_PUBLIC)
def test_hea375_deterministic_mode_unchanged(text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(user_text, settings):
        raise AssertionError("deterministic mode must not call the model router")

    monkeypatch.setattr("hearth_nb.intent_router_ollama.classify_turn_intent_ollama", fail)
    route = asyncio.run(resolve_turn_route(text, SimpleNamespace(intent_router_mode="deterministic")))

    assert route.turn_intent == classify_turn_intent(text) == TurnIntent.WEB_RESEARCH


def test_hea375_hybrid_falls_back_to_rules_when_model_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unavailable(user_text, settings):
        return None

    monkeypatch.setattr("hearth_nb.intent_router_ollama.classify_turn_intent_ollama", unavailable)
    route = asyncio.run(
        resolve_turn_route(_HEA375_PUBLIC[2], SimpleNamespace(intent_router_mode="hybrid"))
    )

    assert route.turn_intent == TurnIntent.WEB_RESEARCH


def test_hea375_router_prompt_covers_private_targets_and_public_topics() -> None:
    from hearth_nb.intent_router_ollama import router_prompt

    prompt = router_prompt()
    for phrase in ("employee handbook", "internal wiki", "not on the web", "quoted phrase"):
        assert phrase in prompt


# HEA-376: multi-clause lookup narrowing vs cancellation via the hybrid/model router
# (Architecture Option C: model-first; private-source veto stays inviolable).
_HEA376_REDIRECT_TO_CHAT = (
    "Look it up on the web. Don't look it up. Search our chat for the score instead."
)
_HEA376_NARROWING = "Search the web for used bikes. Don't search for mountain bikes."
_HEA376_CANCEL = "Look up used bikes. Don't search for used bikes."


@pytest.mark.parametrize("mode", ["hybrid", "ollama"])
@pytest.mark.parametrize(
    "text",
    [
        _HEA376_REDIRECT_TO_CHAT,
        _HEA376_CANCEL,
        "Search the web for used bikes. Don't search for used bikes.",
        "Look it up on the web. Don't look it up.",
    ],
)
def test_hea376_model_cancel_or_redirect_is_not_web(
    mode: str, text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_router_model(monkeypatch, TurnIntent.QUESTION_NO_TOOLS)
    route = asyncio.run(resolve_turn_route(text, SimpleNamespace(intent_router_mode=mode)))

    assert route.turn_intent != TurnIntent.WEB_RESEARCH
    assert "search_web" not in (route.tool_allowlist or ())


@pytest.mark.parametrize("mode", ["hybrid", "ollama"])
@pytest.mark.parametrize(
    "text",
    [
        _HEA376_NARROWING,
        "Search the web for hotels in Rome. Don't search for hostels.",
        "Search the web for running shoes, but don't look for cleats.",
    ],
)
def test_hea376_model_narrowing_keeps_web(
    mode: str, text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert web_lookup_vetoed(text)
    _mock_router_model(monkeypatch, TurnIntent.WEB_RESEARCH)
    route = asyncio.run(resolve_turn_route(text, SimpleNamespace(intent_router_mode=mode)))

    assert route.turn_intent == TurnIntent.WEB_RESEARCH
    assert "search_web" in (route.tool_allowlist or ())


@pytest.mark.parametrize("mode", ["hybrid", "ollama"])
@pytest.mark.parametrize("model_intent", [TurnIntent.WEB_RESEARCH, None])
def test_hea376_negated_lookup_follows_model_not_veto(
    mode: str, model_intent: TurnIntent | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without a private source, a negated lookup is the model's call.
    _mock_router_model(monkeypatch, model_intent)
    route = asyncio.run(
        resolve_turn_route(_HEA376_CANCEL, SimpleNamespace(intent_router_mode=mode))
    )

    assert (route.turn_intent == TurnIntent.WEB_RESEARCH) is (model_intent == TurnIntent.WEB_RESEARCH)


@pytest.mark.parametrize("mode", ["hybrid", "ollama"])
@pytest.mark.parametrize("model_intent", [TurnIntent.WEB_RESEARCH, None])
@pytest.mark.parametrize(
    "text",
    [
        "Look it up in my saved texts about online bike sales. Don't search for mountain bikes.",
        "Look it up in my notes. Don't search for old drafts.",
        "Look it up in my notes",
    ],
)
def test_hea376_private_source_veto_is_inviolable(
    mode: str, model_intent: TurnIntent | None, text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_router_model(monkeypatch, model_intent)
    route = asyncio.run(resolve_turn_route(text, SimpleNamespace(intent_router_mode=mode)))

    assert route.turn_intent != TurnIntent.WEB_RESEARCH
    assert "search_web" not in (route.tool_allowlist or ())


@pytest.mark.parametrize("mode", ["hybrid", "ollama"])
def test_hea376_explicit_web_with_unrelated_clause_still_consults_or_keeps_web(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_router_model(monkeypatch, TurnIntent.WEB_RESEARCH)
    route = asyncio.run(
        resolve_turn_route(
            "Look it up on the web. Don't worry about citations.",
            SimpleNamespace(intent_router_mode=mode),
        )
    )

    assert route.turn_intent == TurnIntent.WEB_RESEARCH


@pytest.mark.parametrize("text", [_HEA376_REDIRECT_TO_CHAT, _HEA376_NARROWING, _HEA376_CANCEL])
def test_hea376_deterministic_mode_unchanged(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(user_text, settings):
        raise AssertionError("deterministic mode must not call the model router")

    monkeypatch.setattr("hearth_nb.intent_router_ollama.classify_turn_intent_ollama", fail)
    route = asyncio.run(
        resolve_turn_route(text, SimpleNamespace(intent_router_mode="deterministic"))
    )

    assert route.turn_intent == classify_turn_intent(text)


@pytest.mark.parametrize("mode", ["hybrid", "ollama"])
@pytest.mark.parametrize(
    "text",
    [
        "Look it up on the web. Don't look it up. Search our chat instead.",
        "Look it up on the web. Don't look it up. Search our chat for the score instead.",
        "Look it up on the web. Don't look it up. Check our conversation instead.",
    ],
)
def test_hea376_chat_redirect_keeps_veto(mode: str, text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_router_model(monkeypatch, TurnIntent.WEB_RESEARCH)
    route = asyncio.run(resolve_turn_route(text, SimpleNamespace(intent_router_mode=mode)))

    assert route.turn_intent != TurnIntent.WEB_RESEARCH


@pytest.mark.parametrize("mode", ["hybrid", "ollama"])
@pytest.mark.parametrize("text", ["Look it up on the web. The quote is \"Don't search for perfection.\".", "Look it up on the web for the phrase 'don't search'."])
def test_hea376_quoted_negation_keeps_explicit_web_bypass(
    mode: str, text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(user_text, settings):
        raise AssertionError("quoted negation must not skip the explicit-web bypass")

    monkeypatch.setattr("hearth_nb.intent_router_ollama.classify_turn_intent_ollama", fail)
    route = asyncio.run(resolve_turn_route(text, SimpleNamespace(intent_router_mode=mode)))

    assert route.turn_intent == TurnIntent.WEB_RESEARCH


@pytest.mark.parametrize("mode", ["hybrid", "ollama"])
def test_hea390_chat_redirect_on_empty_router_result(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    classify = AsyncMock(return_value=None)
    monkeypatch.setattr("hearth_nb.intent_router_ollama.classify_turn_intent_ollama", classify)
    settings = SimpleNamespace(intent_router_mode=mode)
    route = asyncio.run(resolve_turn_route(_HEA376_REDIRECT_TO_CHAT, settings))

    classify.assert_awaited_once_with(_HEA376_REDIRECT_TO_CHAT, settings)
    assert route.turn_intent == TurnIntent.QUESTION_NO_TOOLS
    assert route.tool_profile == "none"


def test_hea376_router_prompt_covers_narrowing_and_cancel() -> None:
    from hearth_nb.intent_router_ollama import router_prompt

    prompt = router_prompt()
    for phrase in ("excludes only part of the topic", "cancels the lookup", "employee handbook"):
        assert phrase in prompt
