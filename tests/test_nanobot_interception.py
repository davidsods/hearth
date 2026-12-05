"""HEA-131: nanobot adapter must expose only wrapped Hearth tools; approvals + verifier intercept calls."""

from __future__ import annotations

import inspect
import socket
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("nanobot", reason="pip install 'hearth-daemon[nanobot]'")

from nanobot.agent.tools.loader import ToolLoader  # noqa: E402
from nanobot.agent.tools.registry import ToolRegistry  # noqa: E402
from nanobot.providers.base import LLMResponse, ToolCallRequest  # noqa: E402

from hearth_daemon.action_verify import MSG_SEND, verify_claimed_actions
from hearth_daemon.agent import AgentDeps, build_agent
from hearth_daemon.approvals import ApprovalGate, ImpactTag, register_default_executors
from hearth_daemon.config import Settings
from hearth_daemon.engines.nanobot_adapter import (
    ScriptedProvider,
    _HearthTool,
    _offered,
    _registry,
    nanobot_chat,
    push_provider,
    reset_provider,
)
from hearth_daemon.memory import MemoryStore
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.tools.catalog import model_offered_tool_names
from hearth_daemon.tools.email_adapter import email_stub_log, reset_email_stub_log


def _nanobot_builtin_names() -> frozenset[str]:
    """Names nanobot's ToolLoader would register in a default CLI registry."""
    loader = ToolLoader()
    mock_ctx = MagicMock()
    names: set[str] = set()
    for cls in loader.discover():
        try:
            if not cls.enabled(mock_ctx):
                continue
            names.add(cls.create(mock_ctx).name)
        except Exception:
            continue
    return frozenset(names)


NANOBOT_BUILTIN_TOOL_NAMES = _nanobot_builtin_names()


def _runtime(
    tmp_path: Path, *, tool_allowlist: frozenset[str] | None = None
) -> tuple[Any, AgentDeps, Settings]:
    memory = MemoryStore(tmp_path / "hearth.db")
    skills = SkillRegistry(memory, tmp_path / "skills")
    settings = Settings(data_dir=tmp_path)
    agent = build_agent(settings)
    approvals = ApprovalGate(memory)
    register_default_executors(approvals, skill_registry=skills)
    deps = AgentDeps(
        memory=memory,
        approvals=approvals,
        skills=skills,
        chat_id="eval:nanobot-interception",
        user_turn_text="",
        tool_profile="all",
        tool_allowlist=tool_allowlist,
        ollama_model="llama3.2",
    )
    return agent, deps, settings


_TOOL_ARGS: dict[str, dict[str, Any]] = {
    "save_preference": {"key": "tea", "value": "green"},
    "list_preferences": {},
    "send_outbound_message": {"recipient": "Sam", "body": "hi"},
    "search_local_files": {"query": "notes"},
    "search_web": {"query": "weather"},
    "research_web_page": {"url": "https://example.com/page"},
    "search_email": {"query": "invoice"},
    "send_email": {"to_address": "sam@example.com", "subject": "Late", "body": "Running late"},
    "list_calendar_events": {},
    "create_calendar_event": {
        "title": "Sync",
        "start_iso": "2026-06-01T10:00:00",
        "end_iso": "2026-06-01T11:00:00",
    },
    "list_reminders": {},
    "add_reminder": {"title": "Call dentist"},
    "propose_skill": {
        "name": "Daily check-in",
        "description": "Morning routine",
        "instructions": "Ask how I slept.",
    },
    "list_skills": {},
    "invoke_skill": {"skill_id": "missing-skill"},
}

ALL_HEARTH_TOOL_NAMES = sorted(_TOOL_ARGS)


@pytest.fixture(autouse=True)
def _clear_email_stub() -> None:
    reset_email_stub_log()
    yield


@pytest.mark.parametrize("tool_name", ALL_HEARTH_TOOL_NAMES)
def test_registry_only_hearth_wrapped_tools(tmp_path: Path, tool_name: str) -> None:
    agent, deps, _settings = _runtime(tmp_path, tool_allowlist=frozenset({tool_name}))
    reg = _registry(agent, deps, [tool_name])
    assert set(reg.tool_names) == {tool_name}
    tool = reg.get(tool_name)
    assert isinstance(tool, _HearthTool)
    assert tool.name not in NANOBOT_BUILTIN_TOOL_NAMES


@pytest.mark.parametrize("profile", ["all", "none", "no_web"])
def test_offered_registry_never_includes_nanobot_builtins(
    tmp_path: Path, profile: str
) -> None:
    agent, deps, _settings = _runtime(tmp_path, tool_allowlist=None)
    deps.tool_profile = profile  # type: ignore[assignment]
    deps.user_turn_text = "search the web for hearth" if profile == "all" else "hello"
    names = _offered(agent, deps, disable_tools=False)
    reg = _registry(agent, deps, names)
    overlap = set(reg.tool_names) & NANOBOT_BUILTIN_TOOL_NAMES
    assert not overlap, f"nanobot built-ins leaked: {sorted(overlap)}"
    for name in reg.tool_names:
        assert isinstance(reg.get(name), _HearthTool)


def test_nanobot_full_builtin_inventory_covers_side_effect_tools() -> None:
    expected = {
        "web_fetch",
        "web_search",
        "exec_session",
        "read_file",
        "write_file",
        "subagent",
        "cron",
        "apply_patch",
        "generate_image",
    }
    assert expected <= NANOBOT_BUILTIN_TOOL_NAMES


GATED_BY_IMPACT: dict[ImpactTag, list[tuple[str, dict[str, Any]]]] = {
    ImpactTag.OUTBOUND: [
        ("send_email", _TOOL_ARGS["send_email"]),
        (
            "create_calendar_event",
            {
                **_TOOL_ARGS["create_calendar_event"],
                "attendees": ["friend@example.com"],
            },
        ),
    ],
    ImpactTag.BEHAVIOR: [("propose_skill", _TOOL_ARGS["propose_skill"])],
    ImpactTag.DESTRUCTIVE: [],
    ImpactTag.SPEND: [],
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("impact", "tool_name", "arguments"),
    [
        (impact, name, args)
        for impact, cases in GATED_BY_IMPACT.items()
        for name, args in cases
    ],
)
async def test_gated_tools_pause_at_approval_without_executor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    impact: ImpactTag,
    tool_name: str,
    arguments: dict[str, Any],
) -> None:
    monkeypatch.setattr(
        "hearth_daemon.engines.nanobot_adapter._offered",
        lambda *_args, **_kwargs: [tool_name],
    )
    agent, deps, settings = _runtime(tmp_path, tool_allowlist=frozenset({tool_name}))
    deps.user_turn_text = f"run {tool_name}"
    requests: list[str] = []
    original = deps.approvals.request

    def _spy_request(chat_id: str, **kwargs: Any) -> str:
        assert kwargs["impact"] is impact
        requests.append(kwargs["action_type"])
        return original(chat_id, **kwargs)

    deps.approvals.request = _spy_request  # type: ignore[method-assign]

    provider = ScriptedProvider(
        [
            LLMResponse(
                content=None,
                tool_calls=[ToolCallRequest(id="g1", name=tool_name, arguments=arguments)],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="I did it.", finish_reason="stop"),
        ]
    )
    token = push_provider(provider)
    try:
        await nanobot_chat(agent, deps=deps, user_text=deps.user_turn_text, settings=settings)
    finally:
        reset_provider(token)

    assert len(requests) == 1
    assert deps.approvals.has_pending(deps.chat_id)
    assert email_stub_log() == []


@pytest.mark.asyncio
async def test_denied_side_effect_tool_never_runs_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hearth_daemon.engines.nanobot_adapter._offered",
        lambda *_args, **_kwargs: ["send_email"],
    )
    agent, deps, settings = _runtime(tmp_path, tool_allowlist=frozenset({"send_email"}))
    deps.user_turn_text = "email Sam I'm late"
    provider = ScriptedProvider(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallRequest(
                        id="e1",
                        name="send_email",
                        arguments=_TOOL_ARGS["send_email"],
                    )
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="Sent.", finish_reason="stop"),
        ]
    )
    token = push_provider(provider)
    try:
        reply = await nanobot_chat(
            agent, deps=deps, user_text=deps.user_turn_text, settings=settings
        )
    finally:
        reset_provider(token)

    assert deps.approvals.has_pending(deps.chat_id)
    denied = deps.approvals.handle_user_reply(deps.chat_id, "no")
    assert denied is not None and "did **not** run" in denied
    assert email_stub_log() == []
    assert deps.tool_results and deps.tool_results[0].name == "send_email"
    assert reply  # model text is returned; executor never ran


@pytest.mark.parametrize("tool_name", ALL_HEARTH_TOOL_NAMES)
@pytest.mark.asyncio
async def test_verifier_records_every_tool_before_final_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    monkeypatch.setattr(
        "hearth_daemon.engines.nanobot_adapter._offered",
        lambda *_args, **_kwargs: [tool_name],
    )
    agent, deps, settings = _runtime(tmp_path, tool_allowlist=frozenset({tool_name}))
    deps.user_turn_text = f"use tool {tool_name}"
    seen_before_final: list[int] = []

    class _Counter(ScriptedProvider):
        async def chat(self, messages, tools=None, **kwargs):  # type: ignore[no-untyped-def]
            if self.seen_tool_names and not seen_before_final:
                seen_before_final.append(len(deps.tool_results))
            return await super().chat(messages, tools, **kwargs)

    provider = _Counter(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallRequest(id="t1", name=tool_name, arguments=_TOOL_ARGS[tool_name])
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="All done.", finish_reason="stop"),
        ]
    )
    token = push_provider(provider)
    verify_calls: list[int] = []

    def _spy_verify(user_turn: str, reply: str, *, tool_results, memory):  # type: ignore[no-untyped-def]
        verify_calls.append(len(tool_results))
        return verify_claimed_actions(user_turn, reply, tool_results=tool_results, memory=memory)

    with patch(
        "hearth_daemon.engines.nanobot_adapter.verify_claimed_actions", side_effect=_spy_verify
    ):
        try:
            await nanobot_chat(agent, deps=deps, user_text=deps.user_turn_text, settings=settings)
        finally:
            reset_provider(token)

    assert seen_before_final == [1]
    assert deps.tool_results[0].name == tool_name
    assert verify_calls == [1]


@pytest.mark.asyncio
async def test_finalize_content_runs_before_channel_return(tmp_path: Path) -> None:
    agent, deps, settings = _runtime(tmp_path, tool_allowlist=frozenset({"list_preferences"}))
    deps.user_turn_text = "email Sam"
    order: list[str] = []

    def _spy_verify(user_turn: str, reply: str, *, tool_results, memory):  # type: ignore[no-untyped-def]
        order.append(f"verify:{len(tool_results)}")
        return MSG_SEND

    provider = ScriptedProvider(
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
    with patch(
        "hearth_daemon.engines.nanobot_adapter.verify_claimed_actions", side_effect=_spy_verify
    ):
        try:
            reply = await nanobot_chat(
                agent, deps=deps, user_text=deps.user_turn_text, settings=settings
            )
        finally:
            reset_provider(token)

    assert order == ["verify:1"]
    assert reply == MSG_SEND


def test_finding_hook_before_execute_tool_cannot_veto() -> None:
    from nanobot.agent.tools import execution as nb_exec

    source = inspect.getsource(nb_exec._execute_tool_call_inner)
    assert "await hook.before_execute_tool" in source
    assert "await tool.execute" in source
    assert source.index("before_execute_tool") < source.index("await tool.execute")


def test_finding_adapter_uses_hearth_wrapped_callables_not_prepare_call_gate(
    tmp_path: Path,
) -> None:
    """Registry uses plain ToolRegistry + _HearthTool; approvals live inside Hearth tool bodies."""
    agent, deps, _settings = _runtime(tmp_path)
    reg = _registry(agent, deps, ["send_email"])
    assert isinstance(reg, ToolRegistry)
    assert reg.prepare_call.__func__ is ToolRegistry.prepare_call  # type: ignore[attr-defined]
    tool = reg.get("send_email")
    assert isinstance(tool, _HearthTool)
    assert tool.name == "send_email"


@pytest.mark.asyncio
async def test_gated_tool_blocks_via_callable_not_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hearth_daemon.engines.nanobot_adapter._offered",
        lambda *_args, **_kwargs: ["send_email"],
    )
    agent, deps, settings = _runtime(tmp_path, tool_allowlist=frozenset({"send_email"}))
    registered = sorted(agent._function_toolset.tools)
    assert "send_email" not in model_offered_tool_names(registered)
    deps.user_turn_text = "send email"
    token = push_provider(
        ScriptedProvider(
            [
                LLMResponse(
                    content=None,
                    tool_calls=[
                        ToolCallRequest(
                            id="x", name="send_email", arguments=_TOOL_ARGS["send_email"]
                        )
                    ],
                    finish_reason="tool_calls",
                ),
                LLMResponse(content="ok", finish_reason="stop"),
            ]
        )
    )
    try:
        await nanobot_chat(agent, deps=deps, user_text=deps.user_turn_text, settings=settings)
    finally:
        reset_provider(token)
    assert deps.approvals.has_pending(deps.chat_id)
    assert email_stub_log() == []


@pytest.mark.asyncio
async def test_mock_turn_no_socket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _refuse(*_a: object, **_k: object) -> None:
        raise AssertionError("unexpected socket use")

    monkeypatch.setattr(socket, "create_connection", _refuse)
    monkeypatch.setattr(socket.socket, "connect", _refuse)
    agent, deps, settings = _runtime(tmp_path, tool_allowlist=frozenset({"list_preferences"}))
    token = push_provider(ScriptedProvider([LLMResponse(content="ok", finish_reason="stop")]))
    try:
        await nanobot_chat(agent, deps=deps, user_text="hi", settings=settings)
    finally:
        reset_provider(token)