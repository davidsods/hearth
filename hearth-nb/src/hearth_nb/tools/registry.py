"""Per-turn registry: every tool must be :class:`~hearth_nb.tools.gated.ApprovalGatedTool`."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb.approvals import ApprovalGate, ImpactTag
from hearth_nb.tool_prepare import resolve_offered_tool_names
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.turn_policy import TurnRoute

TOOL_IMPACT: dict[str, ImpactTag] = {
    "send_outbound_message": ImpactTag.OUTBOUND,
    "send_email": ImpactTag.OUTBOUND,
    "create_calendar_event": ImpactTag.OUTBOUND,
    "run_shortcut": ImpactTag.OUTBOUND,
    "propose_skill": ImpactTag.BEHAVIOR,
    "cancel_reminder": ImpactTag.DESTRUCTIVE,
    # search_web / research_web_page are not OUTBOUND-gated (HEA-201): declared egress
    # hosts on each tool call scope network instead of the approval gate.
    "delete_note": ImpactTag.DESTRUCTIVE,
    "forget_person": ImpactTag.DESTRUCTIVE,
    "clear_list": ImpactTag.DESTRUCTIVE,
}

_BUILTIN_NAMES: frozenset[str] = frozenset({
    "exec_session",
    "read_file",
    "write_file",
    "web_search",
    "web_fetch",
    "apply_patch",
    "cron",
    "subagent",
    "generate_image",
})


class RegistrySealError(RuntimeError):
    pass


def is_nanobot_stock_tool(tool: Tool) -> bool:
    from nanobot.agent.tools.mcp import MCPToolWrapper

    if isinstance(tool, MCPToolWrapper):
        return True
    if tool.name in _BUILTIN_NAMES:
        return True
    mod = type(tool).__module__
    return mod.startswith("nanobot.agent.tools.") and mod.split(".")[-1] not in {
        "base",
        "registry",
        "loader",
        "schema",
    }


def wrap_tool(
    tool: Tool,
    *,
    gate: ApprovalGate,
    chat_id: str,
    impact: ImpactTag | None = None,
    tool_impacts: Mapping[str, ImpactTag | None] | None = None,
) -> ApprovalGatedTool:
    if isinstance(tool, ApprovalGatedTool):
        return tool
    if is_nanobot_stock_tool(tool):
        raise RegistrySealError(f"Refusing unwrapped nanobot built-in {tool.name!r}")
    tag: ImpactTag | None
    if tool_impacts is not None and tool.name in tool_impacts:
        tag = tool_impacts[tool.name]
    elif impact is not None:
        tag = impact
    else:
        tag = TOOL_IMPACT.get(tool.name)
        if tag is None and tool.name.startswith("mcp_"):
            tag = ImpactTag.OUTBOUND
    return ApprovalGatedTool(tool, gate=gate, chat_id=chat_id, impact=tag)


def assert_registry_wrapped(registry: ToolRegistry) -> None:
    for name in registry.tool_names:
        tool = registry.get(name)
        if not isinstance(tool, ApprovalGatedTool):
            raise RegistrySealError(f"{name!r} is not ApprovalGatedTool")


def offered_tool_names(registry: ToolRegistry) -> list[str]:
    names: list[str] = []
    for schema in registry.get_definitions():
        fn = schema.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            names.append(fn["name"])
        elif isinstance(schema.get("name"), str):
            names.append(str(schema["name"]))
    return names


def build_tool_registry(
    tools: Iterable[Tool],
    *,
    gate: ApprovalGate,
    chat_id: str,
) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in tools:
        registry.register(wrap_tool(tool, gate=gate, chat_id=chat_id))
    assert_registry_wrapped(registry)
    return registry


def build_routed_tool_registry(
    tools: Iterable[Tool],
    *,
    user_text: str,
    route: TurnRoute,
    gate: ApprovalGate,
    chat_id: str,
) -> ToolRegistry:
    """Register only tools the intent router may advertise to the model this turn."""
    tool_list = list(tools)
    offered = set(
        resolve_offered_tool_names(
            [t.name for t in tool_list],
            profile=route.tool_profile,
            user_turn_text=user_text,
            tool_allowlist=route.tool_allowlist,
        )
    )
    registry = ToolRegistry()
    for tool in tool_list:
        if tool.name in offered:
            registry.register(wrap_tool(tool, gate=gate, chat_id=chat_id))
    if registry.tool_names:
        assert_registry_wrapped(registry)
    return registry