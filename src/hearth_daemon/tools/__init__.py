"""M3 core tools: file search, web research, email, calendar, reminders."""

from __future__ import annotations

from typing import Any


def __getattr__(name: str) -> Any:
    if name == "register_core_tools":
        from hearth_daemon.tools.registry import register_core_tools

        return register_core_tools
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["register_core_tools"]