"""Registered Hearth tools for one nb runtime."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nanobot.agent.tools.base import Tool

from hearth_nb.reminders.runtime import nb_reminders_enabled
from hearth_nb.tools.preferences import preference_tools
from hearth_nb.tools.reminders import reminder_tools

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings


def build_hearth_tool_pool(settings: HearthSettings | None = None) -> list[Tool]:
    del settings
    pool: list[Tool] = list(preference_tools())
    if nb_reminders_enabled():
        pool.extend(reminder_tools())
    return pool