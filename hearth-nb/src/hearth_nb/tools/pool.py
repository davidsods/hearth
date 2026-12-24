"""Registered Hearth tools for one nb runtime.

The provider ``tools`` array is this pool after per-turn routing. Web, preference,
and file tools are always registered (same as the old daemon). When
``HEARTH_NB_FILE_SEARCH_ENABLED`` is on, the full read-only search tool replaces
the default local stub. Reminder, skill, and gated-send tools join when their
flags are on.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from nanobot.agent.tools.base import Tool

from hearth_nb.briefing.runtime import nb_briefing_enabled
from hearth_nb.documents.sheets_flag import sheets_enabled_from_env
from hearth_nb.everyday_runtime import nb_everyday_enabled
from hearth_nb.lists.runtime import nb_lists_enabled
from hearth_nb.notebook.flags import nb_notes_enabled
from hearth_nb.preference_turn import preference_tools, preference_turn_enabled
from hearth_nb.reminders.runtime import nb_reminders_enabled
from hearth_nb.tools.briefing import briefing_tools
from hearth_nb.tools.calendar_read import calendar_read_tools
from hearth_nb.tools.everyday import everyday_tools
from hearth_nb.tools.file_search import SearchLocalFilesTool as FullSearchLocalFilesTool
from hearth_nb.tools.file_search import file_search_enabled
from hearth_nb.tools.gated_send import gated_send_enabled
from hearth_nb.tools.lists import named_list_tools
from hearth_nb.tools.local import ListPreferencesTool
from hearth_nb.tools.local import SavePreferenceTool as LocalSavePreferenceTool
from hearth_nb.tools.local import SearchLocalFilesTool as StubSearchLocalFilesTool
from hearth_nb.tools.contacts import contacts_tools
from hearth_nb.tools.notebook import notebook_tools
from hearth_nb.tools.reminders import reminder_tools
from hearth_nb.tools.sheets_tool import sheets_tools
from hearth_nb.tools.shortcuts import nb_shortcuts_enabled, shortcut_tools
from hearth_nb.tools.web import ResearchWebPageTool, SearchWebTool

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings


def _search_local_files_tool() -> Tool:
    if file_search_enabled():
        return FullSearchLocalFilesTool()
    return StubSearchLocalFilesTool()


def build_hearth_tool_pool(settings: HearthSettings | None = None) -> list[Tool]:
    del settings
    tools: list[Tool] = list(preference_tools())
    if not preference_turn_enabled():
        tools.append(LocalSavePreferenceTool())
        tools.append(ListPreferencesTool())
    tools.extend(
        [
            _search_local_files_tool(),
            SearchWebTool(),
            ResearchWebPageTool(),
        ]
    )
    if nb_reminders_enabled():
        tools.extend(reminder_tools())
    from hearth_nb.calendar_read import nb_calendar_read_enabled

    if nb_calendar_read_enabled():
        tools.extend(calendar_read_tools())
    from hearth_nb.calendar_write import nb_calendar_write_enabled

    if nb_calendar_write_enabled():
        from hearth_nb.tools.calendar_write import calendar_write_tools

        tools.extend(calendar_write_tools())
    from hearth_nb.contacts.runtime import nb_contacts_enabled

    if nb_contacts_enabled():
        tools.extend(contacts_tools())
    from hearth_nb.directions.runtime import nb_directions_enabled

    if nb_directions_enabled():
        from hearth_nb.tools.directions import directions_tools

        tools.extend(directions_tools())
    from hearth_nb.mail.flags import nb_mail_read_enabled

    if nb_mail_read_enabled():
        from hearth_nb.tools.mail_read import mail_read_tools

        tools.extend(mail_read_tools())
    if nb_briefing_enabled():
        tools.extend(briefing_tools())
    from hearth_nb.scheduled_tasks import scheduled_tasks_enabled

    if scheduled_tasks_enabled():
        from hearth_nb.tools.scheduled_tasks import scheduled_task_tools

        tools.extend(scheduled_task_tools())
    if nb_notes_enabled():
        tools.extend(notebook_tools())
        from hearth_nb.tools.memory_review import memory_review_tools

        tools.extend(memory_review_tools())
    if nb_lists_enabled():
        tools.extend(named_list_tools())
    from hearth_nb.send.flags import nb_send_enabled

    if nb_send_enabled():
        from hearth_nb.tools.outbound_send import SendOutboundMessageTool

        tools.append(SendOutboundMessageTool())
    elif gated_send_enabled():
        from hearth_nb.tools.gated_send import SendOutboundMessageTool

        tools.append(SendOutboundMessageTool())
    if nb_shortcuts_enabled():
        tools.extend(shortcut_tools())
    if nb_everyday_enabled():
        tools.extend(everyday_tools())
    from hearth_nb.file_organize_config import organize_files_enabled

    if organize_files_enabled():
        from hearth_nb.tools.file_organize import file_organize_tools

        tools.extend(file_organize_tools())
    if sheets_enabled_from_env():
        tools.extend(sheets_tools())
    if (os.environ.get("HEARTH_NB_BROWSER_ENABLED") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        from hearth_nb.browser.tools import browser_tools

        tools.extend(browser_tools())
    return tools