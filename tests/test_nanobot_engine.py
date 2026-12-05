"""HEA-121: nanobot eval engine, hermetic mock model (no Ollama, no network)."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

pytest.importorskip("nanobot", reason="pip install 'hearth-daemon[nanobot]'")

from nanobot.providers.base import LLMResponse, ToolCallRequest  # noqa: E402

from hearth_daemon.action_verify import MSG_SEND
from hearth_daemon.agent import AgentDeps, build_agent
from hearth_daemon.approvals import ApprovalGate
from hearth_daemon.config import Settings
from hearth_daemon.engines.nanobot_adapter import (
    ScriptedProvider,
    install_nanobot_chat,
    nanobot_chat,
    push_provider,
    reset_provider,
)
from hearth_daemon.engines.select import ENGINE_ENV, install_eval_engine, selected_engine
from hearth_daemon.memory import MemoryStore
from hearth_daemon.skills.registry import SkillRegistry


def _runtime(tmp_path: Path):
    memory = MemoryStore(tmp_path / "hearth.db")
    skills = SkillRegistry(memory, tmp_path / "skills")
    settings = Settings(data_dir=tmp_path)
    agent = build_agent(settings)
    deps = AgentDeps(
        memory=memory,
        approvals=ApprovalGate(memory),
        skills=skills,
        chat_id="eval:nanobot",
        user_turn_text="list my preferences",
        tool_profile="all",
        tool_allowlist=frozenset({"list_preferences"}),
        ollama_model="llama3.2",
    )
    return agent, deps, settings


def test_engine_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENGINE_ENV, raising=False)
    assert selected_engine(None) == "pydantic"
    assert selected_engine("nanobot") == "nanobot"
    monkeypatch.setenv(ENGINE_ENV, "nanobot")
    assert selected_engine(None) == "nanobot"
    assert selected_engine("pydantic") == "pydantic"


def test_default_engine_does_not_replace_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    import hearth_daemon.session as session

    monkeypatch.delenv(ENGINE_ENV, raising=False)
    original = session.chat
    assert install_eval_engine(None) == "pydantic"
    assert session.chat is original


@pytest.mark.asyncio
async def test_hides_tools_per_turn(tmp_path: Path) -> None:
    agent, deps, settings = _runtime(tmp_path)
    provider = ScriptedProvider([LLMResponse(content="None saved.", finish_reason="stop")])
    token = push_provider(provider)
    try:
        await nanobot_chat(agent, deps=deps, user_text="list my preferences", settings=settings)
    finally:
        reset_provider(token)
    assert provider.seen_tool_names
    assert provider.seen_tool_names[0] == ["list_preferences"]

    deps.tool_profile = "none"
    provider = ScriptedProvider([LLMResponse(content="Hello.", finish_reason="stop")])
    token = push_provider(provider)
    try:
        await nanobot_chat(agent, deps=deps, user_text="hello", settings=settings)
    finally:
        reset_provider(token)
    assert provider.seen_tool_names[0] == []


@pytest.mark.asyncio
async def test_verifier_sees_tool_result_before_reply(tmp_path: Path) -> None:
    agent, deps, settings = _runtime(tmp_path)
    deps.user_turn_text = "email Sam that I am running late"
    seen: list[int] = []

    class _Ordering(ScriptedProvider):
        async def chat(self, messages, tools=None, **kwargs):  # type: ignore[no-untyped-def]
            if self.seen_tool_names:
                seen.append(len(deps.tool_results))
            return await super().chat(messages, tools, **kwargs)

    provider = _Ordering(
        [
            LLMResponse(
                content=None,
                tool_calls=[ToolCallRequest(id="c1", name="list_preferences", arguments={})],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="I sent the email", finish_reason="stop"),
        ]
    )
    token = push_provider(provider)
    try:
        reply = await nanobot_chat(
            agent, deps=deps, user_text=deps.user_turn_text, settings=settings
        )
    finally:
        reset_provider(token)
    assert seen == [1]
    assert deps.tool_results[0].name == "list_preferences"
    assert reply == MSG_SEND


@pytest.mark.asyncio
async def test_mock_turn_makes_no_outbound_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("nanobot engine opened a socket")

    monkeypatch.setattr(socket, "create_connection", _refuse)
    monkeypatch.setattr(socket.socket, "connect", _refuse)
    agent, deps, settings = _runtime(tmp_path)
    provider = ScriptedProvider([LLMResponse(content="Hello.", finish_reason="stop")])
    token = push_provider(provider)
    try:
        reply = await nanobot_chat(agent, deps=deps, user_text="hello", settings=settings)
    finally:
        reset_provider(token)
    assert reply == "Hello."


def test_install_patches_eval_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    import hearth_daemon.eval.runner as runner
    import hearth_daemon.session as session

    saved = (session.chat, runner.chat)
    monkeypatch.delenv(ENGINE_ENV, raising=False)
    try:
        assert install_eval_engine("nanobot") == "nanobot"
        assert session.chat is nanobot_chat
        assert runner.chat is nanobot_chat
        install_nanobot_chat()
    finally:
        session.chat, runner.chat = saved
