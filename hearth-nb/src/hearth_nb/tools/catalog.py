"""Canonical Hearth tool inventory and model visibility (HEA-39).

Only tools marked ``real`` are advertised to the local model via PrepareTools.
Stub adapters may remain registered for tests and future Mac bridges; they must
not appear on the Ollama wire until implementations are real.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ToolImplementationStatus = Literal["real", "stub", "disabled"]

_REMINDER_TOOLS = frozenset(
    {"add_reminder", "list_reminders", "update_reminder", "cancel_reminder", "complete_reminder"}
)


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
        "stub",
        "Reminders list not wired.",
    ),
    ToolCatalogEntry(
        "add_reminder",
        "stub",
        "Reminders create logs intent only.",
    ),
    ToolCatalogEntry("propose_skill", "real", "Draft skill + approval gate (behavior)."),
    ToolCatalogEntry("list_skills", "real", "Registry listing."),
    ToolCatalogEntry("invoke_skill", "real", "Run enabled skill playbook."),
)

_CATALOG_BY_NAME: dict[str, ToolCatalogEntry] = {e.name: e for e in HEARTH_TOOL_CATALOG}


def catalog_entry(tool_name: str) -> ToolCatalogEntry | None:
    return _CATALOG_BY_NAME.get(tool_name)


def tool_name_offered_to_model(tool_name: str) -> bool:
    """True when this registered tool may be sent to Ollama for a turn."""
    from hearth_nb.reminders.runtime import nb_reminders_enabled

    entry = catalog_entry(tool_name)
    if entry is None:
        return False
    if entry.name in _REMINDER_TOOLS:
        return nb_reminders_enabled()
    return entry.status == "real"


def stub_or_disabled_tool_names() -> frozenset[str]:
    return frozenset(e.name for e in HEARTH_TOOL_CATALOG if e.status != "real")


def model_offered_tool_names(all_registered: list[str]) -> list[str]:
    """Registered tools that are ``real`` and may be advertised."""
    return [n for n in all_registered if tool_name_offered_to_model(n)]