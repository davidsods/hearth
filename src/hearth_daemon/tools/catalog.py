"""Canonical Hearth tool inventory and model visibility (HEA-39).

Only tools marked ``real`` are advertised to the local model via PrepareTools.
Stub adapters may remain registered for tests and future Mac bridges; they must
not appear on the Ollama wire until implementations are real.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ToolImplementationStatus = Literal["real", "stub", "disabled"]


@dataclass(frozen=True)
class ToolCatalogEntry:
    name: str
    status: ToolImplementationStatus
    notes: str


# Keep in sync with docs/tools-status.md (same order).
HEARTH_TOOL_CATALOG: tuple[ToolCatalogEntry, ...] = (
    ToolCatalogEntry("save_preference", "real", "SQLite durable prefs."),
    ToolCatalogEntry("list_preferences", "real", "Read stored prefs."),
    ToolCatalogEntry(
        "send_outbound_message",
        "disabled",
        "Outbound channel send; beta disables stub delivery and model access.",
    ),
    ToolCatalogEntry(
        "search_local_files",
        "real",
        "Spotlight on macOS; bounded walk fallback off-Mac/CI.",
    ),
    ToolCatalogEntry("search_web", "real", "Public web search when HEARTH_WEB_RESEARCH_ENABLED."),
    ToolCatalogEntry("research_web_page", "real", "Fetch public https pages when web research on."),
    ToolCatalogEntry(
        "search_email",
        "stub",
        "Mail.app search returns placeholder rows until Mail bridge.",
    ),
    ToolCatalogEntry(
        "send_email",
        "stub",
        "Approval gate works; delivery is logged stub only.",
    ),
    ToolCatalogEntry(
        "list_calendar_events",
        "stub",
        "EventKit list not wired; returns placeholder events.",
    ),
    ToolCatalogEntry(
        "create_calendar_event",
        "stub",
        "EventKit write not wired; solo creates log stub.",
    ),
    ToolCatalogEntry(
        "list_reminders",
        "real",
        "List pending reminders from hearth.db.",
    ),
    ToolCatalogEntry(
        "add_reminder",
        "real",
        "Create reminder in hearth.db (+ EventKit mirror when available).",
    ),
    ToolCatalogEntry(
        "update_reminder",
        "real",
        "Edit due time or text for a pending reminder.",
    ),
    ToolCatalogEntry(
        "cancel_reminder",
        "real",
        "Cancel a pending reminder by id or text match.",
    ),
    ToolCatalogEntry(
        "complete_reminder",
        "real",
        "Mark a reminder completed.",
    ),
    ToolCatalogEntry("propose_skill", "real", "Draft skill + approval gate (behavior)."),
    ToolCatalogEntry("list_skills", "real", "Registry listing."),
    ToolCatalogEntry("invoke_skill", "real", "Run enabled skill playbook."),
)

_CATALOG_BY_NAME: dict[str, ToolCatalogEntry] = {e.name: e for e in HEARTH_TOOL_CATALOG}

REMINDER_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "list_reminders",
        "add_reminder",
        "update_reminder",
        "cancel_reminder",
        "complete_reminder",
    }
)

_RUNTIME_MCP_CATALOG: dict[str, ToolCatalogEntry] = {}


def register_mcp_tool_names(names: list[str]) -> None:
    """Register allow-listed MCP tool names as real for PrepareTools."""
    for name in names:
        _RUNTIME_MCP_CATALOG[name] = ToolCatalogEntry(
            name,
            "real",
            "MCP allow-list (stdio subprocess).",
        )


def clear_runtime_mcp_catalog() -> None:
    """Test helper."""
    _RUNTIME_MCP_CATALOG.clear()


def runtime_mcp_tool_names() -> frozenset[str]:
    return frozenset(_RUNTIME_MCP_CATALOG)


def catalog_entry(tool_name: str) -> ToolCatalogEntry | None:
    if tool_name in _RUNTIME_MCP_CATALOG:
        return _RUNTIME_MCP_CATALOG[tool_name]
    return _CATALOG_BY_NAME.get(tool_name)


def tool_name_offered_to_model(
    tool_name: str,
    *,
    reminders_enabled: bool = False,
) -> bool:
    """True when this registered tool may be sent to Ollama for a turn."""
    entry = catalog_entry(tool_name)
    if entry is None:
        # Unknown tools default to hidden until catalogued (fail-safe).
        return False
    if tool_name in REMINDER_TOOL_NAMES and not reminders_enabled:
        return False
    return entry.status == "real"


def stub_or_disabled_tool_names() -> frozenset[str]:
    return frozenset(e.name for e in HEARTH_TOOL_CATALOG if e.status != "real")


def model_offered_tool_names(all_registered: list[str]) -> list[str]:
    """Registered tools that are ``real`` and may be advertised."""
    return [n for n in all_registered if tool_name_offered_to_model(n)]