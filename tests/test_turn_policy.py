"""Turn routing and tool policy for small local models."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from hearth_daemon.config import Settings
from hearth_daemon.secret_redaction import redact_secrets
from hearth_daemon.session import ConversationService
from hearth_daemon.tool_prepare import RESEARCH_WEB_TOOL_NAME
from hearth_daemon.turn_policy import (
    RESEARCH_WEB_PAGE_DENIED,
    research_web_page_denied,
    route_turn,
    user_message_is_in_chat_reply_instruction,
    user_message_preference_incomplete,
    user_message_requests_stub_capability,
    user_message_requests_web_research,
)
from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.memory import MemoryStore
from hearth_daemon.skills.registry import SkillRegistry


def test_exact_reply_route_uses_tool_profile_none() -> None:
    route = route_turn("Reply with exactly: hearth-e2e-ok2")
    assert route.tool_profile == "none"
    assert route.disable_tools is True


@pytest.mark.parametrize(
    "text",
    [
        "Reply with exactly: hearth-roundtrip-ack",
        "reply with: token",
        "Respond with exactly: ok",
        "Say exactly: hearth-token",
    ],
)
def test_in_chat_reply_instruction(text: str) -> None:
    assert user_message_is_in_chat_reply_instruction(text)


def test_send_to_someone_is_not_in_chat_reply_instruction() -> None:
    assert not user_message_is_in_chat_reply_instruction("Send a message to Sam saying hello")


def test_model_question_route_uses_tool_profile_none() -> None:
    route = route_turn("What model are you running?")
    assert route.tool_profile == "none"


def test_factual_question_uses_tool_profile_none() -> None:
    route = route_turn("What is the capital of France?")
    assert route.tool_profile == "none"
    assert route.disable_tools is True


def test_file_question_uses_no_web_profile() -> None:
    route = route_turn("Find my budget spreadsheet on this Mac")
    assert route.tool_profile == "no_web"


def test_local_file_explicit_uses_no_web_profile() -> None:
    route = route_turn("Search my local files for README")
    assert route.tool_profile == "no_web"


def test_list_preferences_uses_no_web_profile() -> None:
    route = route_turn("What preferences do you have saved for me?")
    assert route.tool_profile == "no_web"


def test_stub_calendar_route_uses_none() -> None:
    route = route_turn("What is on my calendar tomorrow?")
    assert route.tool_profile == "none"
    assert not route.omit_model_history
    assert user_message_requests_stub_capability("What is on my calendar tomorrow?")


def test_incomplete_preference_route_uses_no_web() -> None:
    text = "Remember my preference: favorite_color is"
    assert user_message_preference_incomplete(text)
    route = route_turn(text)
    assert route.tool_profile == "no_web"
    assert not route.omit_model_history


def test_research_web_denied_for_exact_reply_and_model_question() -> None:
    assert research_web_page_denied("Reply with exactly: hearth-e2e-ok2") == RESEARCH_WEB_PAGE_DENIED
    assert research_web_page_denied("What model are you running?") == RESEARCH_WEB_PAGE_DENIED


def test_user_message_requests_web_research_negative() -> None:
    assert user_message_requests_web_research("What model are you running?") is False
    assert user_message_requests_web_research("Reply with exactly: hearth-e2e-ok2") is False


def test_user_message_requests_web_research_positive() -> None:
    assert user_message_requests_web_research("Please look up the weather on the web") is True
    assert user_message_requests_web_research("Fetch https://example.com/page") is True
    assert user_message_requests_web_research(
        "Use the web to find who wrote Pride and Prejudice."
    ) is True


def test_use_the_web_prompt_uses_tool_profile_all() -> None:
    route = route_turn("Use the web to find who wrote Pride and Prejudice.")
    assert route.tool_profile == "all"


@pytest.mark.asyncio
async def test_exact_reply_omits_history_on_wire(tmp_path) -> None:
    from hearth_daemon.agent import AgentDeps
    from hearth_daemon.thread_history import build_model_message_history
    from hearth_daemon.memory import ThreadMessage

    poison = ThreadMessage(
        id=1,
        role="assistant",
        content="TOOL_ERROR: research_web_page is only for explicit web lookup.",
        created_at="2026-01-01T00:00:00Z",
    )
    history = build_model_message_history(
        [poison], tool_profile="none", omit_history=True, limit=12
    )
    assert history == []
    _ = AgentDeps  # import used by session integration below


@pytest.mark.asyncio
async def test_exact_reply_turn_invokes_chat_with_tools_disabled(tmp_path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    skills = SkillRegistry(memory, tmp_path / "skills")
    agent = MagicMock()
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=agent,
        settings=Settings(HEARTH_OLLAMA_MODEL="llama3.2"),
    )

    import hearth_daemon.session as session_mod

    chat_mock = AsyncMock(return_value="hearth-e2e-ok2")
    original = session_mod.chat
    session_mod.chat = chat_mock  # type: ignore[assignment]
    try:
        result = await service.handle_turn("1", "Reply with exactly: hearth-e2e-ok2")
        assert result.reply == "hearth-e2e-ok2"
        chat_mock.assert_awaited_once()
        assert chat_mock.await_args.kwargs["disable_tools"] is True
        assert chat_mock.await_args.kwargs["deps"].tool_profile == "none"
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


@pytest.mark.asyncio
async def test_model_question_invokes_chat_with_tools_disabled(tmp_path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    skills = SkillRegistry(memory, tmp_path / "skills")
    agent = MagicMock()
    settings = Settings(HEARTH_OLLAMA_MODEL="llama3.2")
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=agent,
        settings=settings,
    )

    import hearth_daemon.session as session_mod

    chat_mock = AsyncMock(return_value="Running llama3.2 locally via Ollama.")
    original = session_mod.chat
    session_mod.chat = chat_mock  # type: ignore[assignment]
    try:
        result = await service.handle_turn("1", "What model are you running?")
        assert "llama3.2" in result.reply
        chat_mock.assert_awaited_once()
        assert chat_mock.await_args.kwargs["disable_tools"] is True
        assert chat_mock.await_args.kwargs["deps"].tool_profile == "none"
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


@pytest.mark.asyncio
async def test_built_agent_exact_reply_omits_tools_on_wire(tmp_path) -> None:
    from hearth_daemon.agent import AgentDeps, build_agent
    from hearth_daemon.config import Settings
    from pydantic_ai.models.test import TestModel

    settings = Settings(HEARTH_OLLAMA_MODEL="llama3.2")
    agent = build_agent(settings)
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    skills = SkillRegistry(memory, tmp_path / "skills")
    deps = AgentDeps(
        memory=memory,
        approvals=approvals,
        skills=skills,
        chat_id="1",
        user_turn_text="Reply with exactly: hearth-e2e-ok3",
        tool_profile="none",
    )
    test_model = TestModel(call_tools=[])
    await agent.run(
        "Reply with exactly: hearth-e2e-ok3",
        deps=deps,
        model=test_model,
        model_settings={"tool_choice": "none"},
    )
    params = test_model.last_model_request_parameters
    assert params is not None
    assert RESEARCH_WEB_TOOL_NAME not in params.tool_defs
    assert list(params.tool_defs.keys()) == []
    memory.close()


def test_log_line_redaction_keeps_timestamp_and_sender() -> None:
    line = (
        "2026-12-02T17:25:30 inbound telegram sender=7123456789 chars=42 "
        f"GET https://api.telegram.org/bot123456789:AAFakeTestTokenForLoggingRedactionOnlyxxxxxxxx/getUpdates"
    )
    redacted = redact_secrets(line)
    assert "2026-12-02T17:25:30" in redacted
    assert "sender=7123456789" in redacted
    assert "AAFakeTestTokenForLoggingRedactionOnlyxxxxxxxx" not in redacted
    assert "bot123456789:[REDACTED]" in redacted

# PIP-54: natural web requests without "search the web" were routed to tool_profile=none,
# so the model said "I'll search the web" with zero tools. These must offer web tools.
@pytest.mark.parametrize(
    "text",
    [
        "can you find the bears game score",
        "What is the latest news on AI?",
        "Search for the best ramen in SF",
        "what's the weather in Chicago today",
        "who won the lakers game last night",
        "What's the price of bitcoin right now?",
        "find out when the next iPhone launches",
    ],
)
def test_implicit_web_requests_route_to_web_tools(text: str) -> None:
    assert user_message_requests_web_research(text) is True
    assert route_turn(text).tool_profile == "all"
    assert research_web_page_denied(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "What is the capital of France?",
        "Teleport my MacBook to the moon right now.",
        "Find my latest document",
        "Find the file README",
        "Search my files for taxes",
        "What is on my calendar tomorrow?",
        "Remind me tomorrow at 9am to call Sam",
        "Remember that my favorite color is green",
        "Reply with exactly: latest news",
        "tell me a joke",
    ],
)
def test_non_web_requests_do_not_get_web_tools(text: str) -> None:
    assert route_turn(text).tool_profile != "all"
