"""Canonical Hearth tool inventory and model visibility (HEA-39).

``tool_name_offered_to_model`` decides the Ollama wire. Real tools are offered.
Reminder, skill, and gated-send names are offered only when their flags are on.
Names missing from this catalog stay hidden.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ToolImplementationStatus = Literal["real", "stub", "disabled"]

_REMINDER_TOOLS = frozenset(
    {
        "add_reminder",
        "list_reminders",
        "update_reminder",
        "cancel_reminder",
        "complete_reminder",
        "snooze_reminder",
    }
)
_CALENDAR_READ_TOOLS = frozenset({"list_calendar_events"})
_CALENDAR_WRITE_TOOLS = frozenset({"create_event", "update_event"})
_CONTACTS_TOOLS = frozenset({"find_contact"})
_DIRECTIONS_TOOLS = frozenset({"travel_time", "search_nearby"})
_MAIL_READ_TOOLS = frozenset({"mail_list_recent", "mail_read", "mail_search"})
_GOOGLE_READ_TOOLS = frozenset({"gmail_read_recent"})
_BRIEFING_TOOLS = frozenset({"configure_daily_briefing", "stop_daily_briefing"})
_SCHEDULED_TASK_TOOLS = frozenset({"schedule_task", "unschedule_task"})
_LIST_TOOLS = frozenset({"add_to_list", "remove_from_list", "read_list", "clear_list"})
_SKILL_TOOLS = frozenset({"propose_skill", "list_skills", "invoke_skill"})
_SHORTCUT_TOOLS = frozenset({"list_shortcuts", "run_shortcut"})
_APPLE_REMINDER_TOOLS = frozenset({"apple_reminders_add"})
_BROWSER_TOOLS = frozenset({
    "browser_open",
    "browser_read",
    "browser_extract",
    "browser_find_links",
})
_EVERYDAY_TOOLS = frozenset({"everyday_compute"})
_SHEETS_TOOLS = frozenset({"query_spreadsheet"})
_NOTEBOOK_TOOLS = frozenset({
    "add_note",
    "list_notes",
    "search_notes",
    "delete_note",
    "remember_person",
    "recall_person",
    "forget_person",
    "review_memory",
    "forget_memory",
    "correct_memory",
})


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
        "Outbound send when HEARTH_NB_SEND_ENABLED or stub when HEARTH_NB_GATED_SEND_ENABLED.",
    ),
    ToolCatalogEntry(
        "search_local_files",
        "real",
        "Bounded walk search when HEARTH_NB_FILE_SEARCH_ENABLED.",
    ),
    ToolCatalogEntry("apply_file_organize_plan", "disabled", "Approval-gated local file changes."),
    ToolCatalogEntry("search_web", "real", "Public web search when HEARTH_WEB_RESEARCH_ENABLED."),
    ToolCatalogEntry("research_web_page", "real", "Fetch public https pages when web research on."),
    ToolCatalogEntry(
        "browser_open",
        "disabled",
        "Read-only Hearth browser (GET only) when HEARTH_NB_BROWSER_ENABLED.",
    ),
    ToolCatalogEntry(
        "browser_read",
        "disabled",
        "Read visible browser page text when HEARTH_NB_BROWSER_ENABLED.",
    ),
    ToolCatalogEntry(
        "browser_extract",
        "disabled",
        "Extract browser page fragment when HEARTH_NB_BROWSER_ENABLED.",
    ),
    ToolCatalogEntry(
        "browser_find_links",
        "disabled",
        "List links on the current browser page when HEARTH_NB_BROWSER_ENABLED.",
    ),
    ToolCatalogEntry(
        "search_email",
        "disabled",
        "Use an allow-listed MCP server (mcp-servers.json), not built-in stubs.",
    ),
    ToolCatalogEntry(
        "mail_list_recent",
        "disabled",
        "Read Mail inbox when HEARTH_NB_MAIL_READ_ENABLED (osascript JXA, read-only).",
    ),
    ToolCatalogEntry(
        "mail_read",
        "disabled",
        "Read one Mail message when HEARTH_NB_MAIL_READ_ENABLED.",
    ),
    ToolCatalogEntry(
        "mail_search",
        "disabled",
        "Search Mail when HEARTH_NB_MAIL_READ_ENABLED.",
    ),
    ToolCatalogEntry(
        "gmail_read_recent",
        "disabled",
        "Read Gmail inbox when HEARTH_NB_GOOGLE_CONNECT_ENABLED (read-only API).",
    ),
    ToolCatalogEntry(
        "send_email",
        "disabled",
        "Use an allow-listed MCP server when HEARTH_MCP_ENABLED is on.",
    ),
    ToolCatalogEntry(
        "list_calendar_events",
        "disabled",
        "Read macOS Calendar when HEARTH_NB_CALENDAR_READ_ENABLED (EventKit via PyObjC, MIT).",
    ),
    ToolCatalogEntry(
        "find_contact",
        "disabled",
        "Read macOS Contacts when HEARTH_NB_CONTACTS_ENABLED (CNContactStore via PyObjC, MIT).",
    ),
    ToolCatalogEntry(
        "travel_time",
        "disabled",
        "ETA and Apple Maps link when HEARTH_NB_DIRECTIONS_ENABLED (MapKit helper subprocess).",
    ),
    ToolCatalogEntry(
        "search_nearby",
        "disabled",
        "Nearby category search when HEARTH_NB_DIRECTIONS_ENABLED (MapKit helper subprocess).",
    ),
    ToolCatalogEntry(
        "create_event",
        "disabled",
        "Create macOS Calendar events when HEARTH_NB_CALENDAR_WRITE_ENABLED (EventKit, approval-gated).",
    ),
    ToolCatalogEntry(
        "update_event",
        "disabled",
        "Move or update calendar events when HEARTH_NB_CALENDAR_WRITE_ENABLED (approval-gated).",
    ),
    ToolCatalogEntry(
        "list_reminders",
        "disabled",
        "Native nb SQLite reminders when HEARTH_NB_REMINDERS_ENABLED.",
    ),
    ToolCatalogEntry(
        "add_reminder",
        "disabled",
        "Native nb SQLite reminders when HEARTH_NB_REMINDERS_ENABLED.",
    ),
    ToolCatalogEntry(
        "update_reminder",
        "disabled",
        "Native nb SQLite reminders when HEARTH_NB_REMINDERS_ENABLED.",
    ),
    ToolCatalogEntry(
        "cancel_reminder",
        "disabled",
        "Native nb SQLite reminders when HEARTH_NB_REMINDERS_ENABLED.",
    ),
    ToolCatalogEntry(
        "complete_reminder",
        "disabled",
        "Native nb SQLite reminders when HEARTH_NB_REMINDERS_ENABLED.",
    ),
    ToolCatalogEntry(
        "snooze_reminder",
        "disabled",
        "Snooze a reminder that just fired when HEARTH_NB_REMINDERS_ENABLED.",
    ),
    ToolCatalogEntry(
        "list_shortcuts",
        "disabled",
        "Apple Shortcuts names when HEARTH_NB_SHORTCUTS_ENABLED.",
    ),
    ToolCatalogEntry(
        "run_shortcut",
        "disabled",
        "Run Apple Shortcuts (approval-gated) when HEARTH_NB_SHORTCUTS_ENABLED.",
    ),
    ToolCatalogEntry(
        "apple_reminders_add",
        "disabled",
        "Add macOS Reminders (EventKit, approval-gated) when HEARTH_NB_APPLE_REMINDERS_ENABLED.",
    ),
    ToolCatalogEntry(
        "configure_daily_briefing",
        "disabled",
        "Daily briefing when HEARTH_NB_BRIEFING_ENABLED.",
    ),
    ToolCatalogEntry(
        "stop_daily_briefing",
        "disabled",
        "Daily briefing when HEARTH_NB_BRIEFING_ENABLED.",
    ),
    ToolCatalogEntry(
        "schedule_task",
        "disabled",
        "Save a request to run on a schedule (approval-gated) when HEARTH_NB_SCHEDULED_TASKS_ENABLED.",
    ),
    ToolCatalogEntry(
        "unschedule_task",
        "disabled",
        "Remove a scheduled request (approval-gated) when HEARTH_NB_SCHEDULED_TASKS_ENABLED.",
    ),
    ToolCatalogEntry("propose_skill", "real", "Draft skill + approval gate (behavior)."),
    ToolCatalogEntry("list_skills", "real", "Registry listing."),
    ToolCatalogEntry("invoke_skill", "real", "Run enabled skill playbook."),
    ToolCatalogEntry(
        "everyday_compute",
        "disabled",
        "Math, units, dates, and time zones when HEARTH_NB_EVERYDAY_ENABLED.",
    ),
    ToolCatalogEntry(
        "query_spreadsheet",
        "disabled",
        "CSV/XLSX aggregates when HEARTH_NB_SHEETS_ENABLED.",
    ),
    ToolCatalogEntry(
        "add_note",
        "disabled",
        "Local nb notes in hearth.db when HEARTH_NB_NOTES_ENABLED.",
    ),
    ToolCatalogEntry(
        "list_notes",
        "disabled",
        "Local nb notes when HEARTH_NB_NOTES_ENABLED.",
    ),
    ToolCatalogEntry(
        "search_notes",
        "disabled",
        "Local nb notes when HEARTH_NB_NOTES_ENABLED.",
    ),
    ToolCatalogEntry(
        "delete_note",
        "disabled",
        "Delete nb note when HEARTH_NB_NOTES_ENABLED (approval-gated).",
    ),
    ToolCatalogEntry(
        "remember_person",
        "disabled",
        "People memory in hearth.db when HEARTH_NB_NOTES_ENABLED.",
    ),
    ToolCatalogEntry(
        "recall_person",
        "disabled",
        "People memory when HEARTH_NB_NOTES_ENABLED.",
    ),
    ToolCatalogEntry(
        "forget_person",
        "disabled",
        "Forget saved person when HEARTH_NB_NOTES_ENABLED (approval-gated).",
    ),
    ToolCatalogEntry("review_memory", "disabled", "Numbered view of saved preferences, people and notes when HEARTH_NB_NOTES_ENABLED."),
    ToolCatalogEntry("forget_memory", "disabled", "Forget one remembered item when HEARTH_NB_NOTES_ENABLED (approval-gated)."),
    ToolCatalogEntry("correct_memory", "disabled", "Change one remembered item when HEARTH_NB_NOTES_ENABLED (approval-gated)."),
    ToolCatalogEntry("add_to_list", "disabled", "HEARTH_NB_LISTS_ENABLED."),
    ToolCatalogEntry("remove_from_list", "disabled", "HEARTH_NB_LISTS_ENABLED."),
    ToolCatalogEntry("read_list", "disabled", "HEARTH_NB_LISTS_ENABLED."),
    ToolCatalogEntry("clear_list", "disabled", "HEARTH_NB_LISTS_ENABLED destructive."),
)

_CATALOG_BY_NAME: dict[str, ToolCatalogEntry] = {e.name: e for e in HEARTH_TOOL_CATALOG}
_BROWSER_ACTION_CATALOG = {
    entry.name: entry for entry in (
        ToolCatalogEntry("browser_click", "disabled", "Browser click."),
        ToolCatalogEntry("browser_fill", "disabled", "Browser field fill."),
        ToolCatalogEntry("browser_submit", "disabled", "Browser form submit."),
    )
}


def hearth_tool_catalog() -> tuple[ToolCatalogEntry, ...]:
    from hearth_nb.flags import nb_browser_actions_enabled

    if nb_browser_actions_enabled():
        return (*HEARTH_TOOL_CATALOG, *_BROWSER_ACTION_CATALOG.values())
    return HEARTH_TOOL_CATALOG


def catalog_entry(tool_name: str) -> ToolCatalogEntry | None:
    if tool_name in _BROWSER_ACTION_CATALOG:
        from hearth_nb.flags import nb_browser_actions_enabled

        return _BROWSER_ACTION_CATALOG[tool_name] if nb_browser_actions_enabled() else None
    return _CATALOG_BY_NAME.get(tool_name)


def tool_name_offered_to_model(tool_name: str) -> bool:
    """True when this registered tool may be sent to Ollama for a turn."""
    from hearth_nb.lists.runtime import nb_lists_enabled
    from hearth_nb.reminders.runtime import nb_reminders_enabled

    if tool_name.startswith("mcp_"):
        return True
    entry = catalog_entry(tool_name)
    if entry is None:
        # Unknown tools default to hidden until catalogued (fail-safe).
        return False
    if entry.name == "apply_file_organize_plan":
        from hearth_nb.file_organize_config import organize_files_enabled

        return organize_files_enabled()
    if entry.name in _REMINDER_TOOLS:
        return nb_reminders_enabled()
    if entry.name in _CALENDAR_READ_TOOLS:
        from hearth_nb.calendar_read import nb_calendar_read_enabled

        return nb_calendar_read_enabled()
    if entry.name in _CALENDAR_WRITE_TOOLS:
        from hearth_nb.calendar_write import nb_calendar_write_enabled

        return nb_calendar_write_enabled()
    if entry.name in _CONTACTS_TOOLS:
        from hearth_nb.contacts.runtime import nb_contacts_enabled

        return nb_contacts_enabled()
    if entry.name in _DIRECTIONS_TOOLS:
        from hearth_nb.directions.runtime import nb_directions_enabled

        return nb_directions_enabled()
    if entry.name in _MAIL_READ_TOOLS:
        from hearth_nb.mail.flags import nb_mail_read_enabled

        return nb_mail_read_enabled()
    if entry.name in _GOOGLE_READ_TOOLS:
        from hearth_nb.google.flags import nb_google_connect_enabled

        return nb_google_connect_enabled()
    if entry.name in _BRIEFING_TOOLS:
        from hearth_nb.briefing.runtime import nb_briefing_enabled

        return nb_briefing_enabled()
    if entry.name in _SCHEDULED_TASK_TOOLS:
        from hearth_nb.scheduled_tasks import scheduled_tasks_enabled

        return scheduled_tasks_enabled()
    if entry.name in _LIST_TOOLS:
        return nb_lists_enabled()
    if entry.name == "send_outbound_message":
        from hearth_nb.send.flags import nb_send_enabled
        from hearth_nb.tools.gated_send import gated_send_enabled

        return nb_send_enabled() or gated_send_enabled()
    if entry.name in _SKILL_TOOLS:
        from hearth_nb.skills.loader import skills_enabled_from_env

        return skills_enabled_from_env()
    if entry.name in _SHORTCUT_TOOLS:
        from hearth_nb.tools.shortcuts import nb_shortcuts_enabled

        return nb_shortcuts_enabled()
    if entry.name in _APPLE_REMINDER_TOOLS:
        return False
    if entry.name in _EVERYDAY_TOOLS:
        from hearth_nb.everyday_runtime import nb_everyday_enabled

        return nb_everyday_enabled()
    if entry.name in _SHEETS_TOOLS:
        from hearth_nb.documents.sheets_flag import sheets_enabled_from_env

        return sheets_enabled_from_env()
    if entry.name in _NOTEBOOK_TOOLS:
        from hearth_nb.notebook.flags import nb_notes_enabled

        return nb_notes_enabled()
    if entry.name in _BROWSER_TOOLS:
        from hearth_nb.browser.flags import nb_browser_enabled

        return nb_browser_enabled()
    return entry.status == "real" or entry.name in _BROWSER_ACTION_CATALOG


def stub_or_disabled_tool_names() -> frozenset[str]:
    return frozenset(e.name for e in hearth_tool_catalog() if e.status != "real")


def model_offered_tool_names(all_registered: list[str]) -> list[str]:
    """Registered tools that are ``real`` and may be advertised."""
    return [n for n in all_registered if tool_name_offered_to_model(n)]
