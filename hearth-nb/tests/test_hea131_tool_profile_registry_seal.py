"""HEA-131: every ``tool_profile`` builds a registry with only approval-gated Hearth tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any, get_args

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import HearthSettings
from hearth_nb.tool_prepare import ToolProfile
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.tools.registry import (
    RegistrySealError,
    assert_registry_wrapped,
    build_routed_tool_registry,
    is_nanobot_stock_tool,
)
from hearth_nb.turn_policy import TurnRoute
from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.filesystem import ReadFileTool
from nanobot.agent.tools.registry import ToolRegistry


def iter_tool_profiles() -> tuple[str, ...]:
    """Every profile hearth-nb defines (``ToolProfile`` Literal args)."""
    return get_args(ToolProfile)


def _settings(tmp_path: Path) -> HearthSettings:
    return HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
    )


def _gate(tmp_path: Path) -> ApprovalGate:
    db = tmp_path / "approvals.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    return ApprovalGate(PendingApprovalStore(db))


def _registry_violations(registry: ToolRegistry) -> tuple[list[str], list[str]]:
    unwrapped: list[str] = []
    nanobot: list[str] = []
    for name in registry.tool_names:
        tool = registry.get(name)
        if not isinstance(tool, ApprovalGatedTool):
            unwrapped.append(name)
            if tool is not None and is_nanobot_stock_tool(tool):
                nanobot.append(name)
            continue
        inner = tool.inner
        if is_nanobot_stock_tool(inner):
            nanobot.append(name)
    return unwrapped, nanobot


def assert_tool_profile_registry_sealed(registry: ToolRegistry, *, profile: str) -> None:
    """(a) all ``ApprovalGatedTool``; (b) zero unwrapped; (c) zero nanobot built-ins."""
    unwrapped, nanobot = _registry_violations(registry)
    total = len(registry.tool_names)
    wrapped_count = total - len(unwrapped)
    if unwrapped or nanobot:
        detail = (
            f"tool_profile={profile!r} tools_registered={total} "
            f"approval_gated={wrapped_count} unwrapped_count={len(unwrapped)} "
            f"nanobot_builtin_count={len(nanobot)}"
        )
        if unwrapped:
            detail += f"; unwrapped: {', '.join(unwrapped)}"
        if nanobot:
            detail += f"; nanobot built-ins: {', '.join(nanobot)}"
        raise AssertionError(detail)
    if total:
        assert_registry_wrapped(registry)
    assert wrapped_count == total
    assert len(unwrapped) == 0
    assert len(nanobot) == 0


def _production_turn_route(profile: ToolProfile, pool: list[Tool]) -> TurnRoute:
    if profile == "none":
        return TurnRoute(tool_profile="none")
    return TurnRoute(
        tool_profile=profile,
        tool_allowlist=frozenset(t.name for t in pool),
    )


_USER_TEXT_BY_PROFILE: dict[ToolProfile, str] = {
    "all": "search the web for weather in Seattle today",
    "no_web": "Remember that my favorite drink is tea",
    "none": "What is the capital of France?",
}


@pytest.fixture
def hearth_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Tool]:
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    from hearth_nb.reminders.runtime import reset_reminder_service_for_tests

    reset_reminder_service_for_tests()
    return build_hearth_tool_pool(_settings(tmp_path))


@pytest.mark.parametrize("profile", iter_tool_profiles())
def test_build_routed_registry_sealed_for_every_tool_profile(
    profile: ToolProfile,
    hearth_pool: list[Tool],
    tmp_path: Path,
) -> None:
    route = _production_turn_route(profile, hearth_pool)
    registry = build_routed_tool_registry(
        hearth_pool,
        user_text=_USER_TEXT_BY_PROFILE[profile],
        route=route,
        gate=_gate(tmp_path),
        chat_id=f"hea-131-{profile}",
    )
    assert_tool_profile_registry_sealed(registry, profile=profile)


class _BareTool(Tool):
    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return "bare"

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **_kwargs: Any) -> ToolResult:
        return ToolResult("ran")


def test_registry_seal_check_fails_on_unwrapped_and_nanobot_injected(
    hearth_pool: list[Tool],
    tmp_path: Path,
) -> None:
    registry = build_routed_tool_registry(
        hearth_pool,
        user_text=_USER_TEXT_BY_PROFILE["no_web"],
        route=_production_turn_route("no_web", hearth_pool),
        gate=_gate(tmp_path),
        chat_id="negative-inject",
    )
    registry.register(_BareTool("bare_hearth_tool"))
    registry.register(ReadFileTool())
    with pytest.raises(AssertionError, match="unwrapped") as exc:
        assert_tool_profile_registry_sealed(registry, profile="negative-fixture")
    msg = str(exc.value)
    assert "bare_hearth_tool" in msg
    assert "read_file" in msg


def test_wrap_tool_still_refuses_nanobot_builtin(tmp_path: Path) -> None:
    from hearth_nb.tools.registry import wrap_tool

    gate = ApprovalGate(PendingApprovalStore(tmp_path / "refuse.db"))
    with pytest.raises(RegistrySealError, match="read_file"):
        wrap_tool(ReadFileTool(), gate=gate, chat_id="x")