"""Tool budget (HEA-44): at most 7 tools and ~1.5k schema tokens on the wire."""

from __future__ import annotations

import json
from dataclasses import dataclass

from pydantic_ai.tools import ToolDefinition

MAX_ADVERTISED_TOOLS = 7
MAX_TOOL_SCHEMA_TOKEN_ESTIMATE = 1500


def estimate_schema_tokens(tool_defs: list[ToolDefinition]) -> int:
    """Rough token estimate for OpenAI-style tool schemas (chars / 4)."""
    if not tool_defs:
        return 0
    payload = [
        {
            "name": td.name,
            "description": td.description or "",
            "parameters": td.parameters_json_schema or {},
        }
        for td in tool_defs
    ]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return max(1, len(raw) // 4)


@dataclass(frozen=True)
class ToolBudgetReport:
    offered_count: int
    schema_token_estimate: int
    trimmed_tools: tuple[str, ...]


def apply_tool_budget(
    tool_defs: list[ToolDefinition],
    *,
    mcp_tool_names: frozenset[str],
) -> tuple[list[ToolDefinition], ToolBudgetReport]:
    """Trim lowest-priority MCP tools until count and schema fit the budget."""
    kept = list(tool_defs)
    trimmed: list[str] = []

    def _fits(defs: list[ToolDefinition]) -> bool:
        if len(defs) > MAX_ADVERTISED_TOOLS:
            return False
        return estimate_schema_tokens(defs) <= MAX_TOOL_SCHEMA_TOKEN_ESTIMATE

    while not _fits(kept):
        mcp_candidates = [td for td in kept if td.name in mcp_tool_names]
        if not mcp_candidates:
            # Drop last non-MCP tool only as last resort (should not happen in prod).
            if len(kept) <= 1:
                break
            dropped = kept.pop()
            trimmed.append(dropped.name)
            continue
        dropped = mcp_candidates[-1]
        kept.remove(dropped)
        trimmed.append(dropped.name)

    tokens = estimate_schema_tokens(kept)
    report = ToolBudgetReport(
        offered_count=len(kept),
        schema_token_estimate=tokens,
        trimmed_tools=tuple(trimmed),
    )
    return kept, report