"""HEA-47 intent routing and HEA-44 tool offer caps."""

from __future__ import annotations

from hearth_daemon.agent import build_agent
from hearth_daemon.config import Settings
from hearth_daemon.intent_router import (
    TurnIntent,
    classify_turn_intent,
    resolve_turn_route,
    route_from_intent,
)
from hearth_daemon.model_observability import registered_function_tool_names
from hearth_daemon.tool_prepare import (
    MAX_OFFERED_TOOLS_PER_TURN,
    WEB_INTENT_TOOLS,
    offered_tools_for_user_turn,
    resolve_offered_tool_names,
)
from hearth_daemon.turn_policy import route_turn


def test_classify_factual_question_no_tools() -> None:
    assert classify_turn_intent("What is the capital of France?") == TurnIntent.QUESTION_NO_TOOLS


def test_classify_web_research() -> None:
    assert classify_turn_intent("Please look up weather on the web") == TurnIntent.WEB_RESEARCH


def test_classify_reminder_intent() -> None:
    assert (
        classify_turn_intent("Remind me to call mom at 5", reminders_enabled=True)
        == TurnIntent.REMINDER
    )


def test_classify_reminder_stub_when_flag_off() -> None:
    assert (
        classify_turn_intent("Remind me to call mom at 5", reminders_enabled=False)
        == TurnIntent.STUB_CAPABILITY
    )


def test_reminder_routing_offers_add_only() -> None:
    agent = build_agent(Settings(reminders_enabled=True))
    names = registered_function_tool_names(agent)
    offered = offered_tools_for_user_turn(
        "Remind me to call mom at 5",
        names,
        reminders_enabled=True,
    )
    assert "add_reminder" in offered
    assert len(offered) <= 7


def test_reminder_routing_offers_nothing_when_flag_off() -> None:
    agent = build_agent(Settings())
    names = registered_function_tool_names(agent)
    offered = offered_tools_for_user_turn(
        "Remind me to call mom at 5",
        names,
        reminders_enabled=False,
    )
    assert "add_reminder" not in offered


def test_classify_check_the_web_for() -> None:
    assert classify_turn_intent("Could you check the web for weather in Paris?") == (
        TurnIntent.WEB_RESEARCH
    )


def test_classify_preference_list() -> None:
    assert (
        classify_turn_intent("List my saved preferences in plain text")
        == TurnIntent.PREFERENCE_LIST
    )


def test_url_in_message_routes_before_ollama_hybrid() -> None:
    import asyncio

    async def _run() -> None:
        settings = Settings(HEARTH_INTENT_ROUTER="hybrid")
        prompt = "Fetch https://example.com/doc and summarize"
        route = await resolve_turn_route(prompt, settings)
        assert route.tool_profile == "all"
        from hearth_daemon.tool_prepare import RESEARCH_WEB_TOOL_NAME

        assert route.tool_allowlist == frozenset({RESEARCH_WEB_TOOL_NAME})
        assert route.turn_intent == TurnIntent.WEB_RESEARCH

    asyncio.run(_run())


def test_explicit_url_fetch_offers_research_only() -> None:
    from hearth_daemon.intent_router import build_turn_route
    from hearth_daemon.tool_prepare import RESEARCH_WEB_TOOL_NAME

    route = build_turn_route(
        "Please fetch https://example.com/doc and summarize it.",
        TurnIntent.WEB_RESEARCH,
    )
    assert route.tool_allowlist == frozenset({RESEARCH_WEB_TOOL_NAME})


def test_classify_calendar_tomorrow_stub() -> None:
    assert classify_turn_intent("What's on tomorrow?") == TurnIntent.STUB_CAPABILITY


def test_plain_question_offers_zero_tools() -> None:
    agent = build_agent(Settings())
    names = registered_function_tool_names(agent)
    offered = offered_tools_for_user_turn("What is the capital of Italy?", names)
    assert offered == []


def test_web_question_offers_only_web_tools() -> None:
    agent = build_agent(Settings())
    names = registered_function_tool_names(agent)
    offered = offered_tools_for_user_turn(
        "Please look up the capital of France on the web.", names
    )
    assert set(offered).issubset(WEB_INTENT_TOOLS)
    assert offered


def test_offered_tool_count_never_exceeds_seven() -> None:
    agent = build_agent(Settings())
    names = registered_function_tool_names(agent)
    prompts = [
        "What is the capital of France?",
        "Please search the web for Python tutorials",
        "Find my tax PDF on this Mac",
        "Remember that my favorite color is blue",
        "List skills",
        "Remind me at 5",
    ]
    for prompt in prompts:
        offered = offered_tools_for_user_turn(prompt, names)
        assert len(offered) <= MAX_OFFERED_TOOLS_PER_TURN, (prompt, offered)


def test_route_turn_matches_route_from_intent() -> None:
    text = "Find my spreadsheet on disk"
    assert route_turn(text) == route_from_intent(text)


def test_cap_offered_tools_enforces_limit(monkeypatch) -> None:
    from hearth_daemon import tool_prepare as tp

    monkeypatch.setattr(tp, "MAX_OFFERED_TOOLS_PER_TURN", 3)
    all_real = [
        "save_preference",
        "list_preferences",
        "search_local_files",
        "propose_skill",
        "list_skills",
        "invoke_skill",
    ]
    capped = tp.resolve_offered_tool_names(
        all_real,
        profile="no_web",
        user_turn_text="list skills",
        tool_allowlist=tp.SKILL_INTENT_TOOLS,
    )
    assert len(capped) <= 3


def test_route_from_intent_exception_falls_back(monkeypatch) -> None:
    def _boom(_text: str) -> TurnIntent:
        raise RuntimeError("router parse failed")

    monkeypatch.setattr(
        "hearth_daemon.intent_router.classify_turn_intent",
        _boom,
    )
    route = route_from_intent("hello")
    assert route.tool_profile == "none"