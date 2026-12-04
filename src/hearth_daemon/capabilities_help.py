"""Deterministic capability inventory for help turns (HEA-71)."""

from __future__ import annotations

import re

from hearth_daemon.tools.catalog import HEARTH_TOOL_CATALOG

# User-facing one-liners keyed by tool name (only for real tools).
_REAL_CAPABILITY_LINES: dict[str, str] = {
    "save_preference": "Remember things you tell me (preferences)",
    "list_preferences": "Recall stored preferences",
    "search_local_files": "Search files on your Mac",
    "search_web": "Look things up on the public web",
    "research_web_page": "Open and read a public web page you name",
    "propose_skill": "Draft new skills (with your approval)",
    "list_skills": "List saved skills",
    "invoke_skill": "Run an enabled skill",
    "add_reminder": "Set reminders for you",
    "list_reminders": "List pending reminders",
    "update_reminder": "Edit a reminder",
    "cancel_reminder": "Cancel a reminder",
    "complete_reminder": "Mark a reminder done",
}

_UNAVAILABLE_CATEGORY_LINES: dict[str, str] = {
    "email": "Email (read or send)",
    "calendar": "Calendar",
    "reminders": "Reminders",
    "outbound": "Messaging someone else for you",
}

_CAPABILITIES_HELP = re.compile(
    r"^\s*(?:"
    r"what\s+can\s+you\s+do(?:\s+for\s+me)?"
    r"|what\s+do\s+you\s+do"
    r"|what\s+are\s+you\s+(?:able|capable)\s+to\s+do"
    r"|what\s+are\s+your\s+capabilities"
    r"|list\s+(?:your\s+)?capabilities"
    r"|what\s+(?:features|capabilities)\s+do\s+you\s+have"
    r"|how\s+can\s+you\s+help(?:\s+me)?"
    r")\s*\??\s*$",
    re.IGNORECASE,
)

_HELP_ONLY = re.compile(r"^\s*help\s*\??\s*$", re.IGNORECASE)


def user_message_requests_capabilities_help(text: str) -> bool:
    """True when the user asked for a capability inventory (not task help)."""
    stripped = text.strip()
    if not stripped:
        return False
    if _HELP_ONLY.match(stripped):
        return True
    if _CAPABILITIES_HELP.match(stripped):
        return True
    return False


def _real_tool_names(*, web_research_enabled: bool, reminders_enabled: bool = False) -> list[str]:
    from hearth_daemon.tools.catalog import REMINDER_TOOL_NAMES

    names: list[str] = []
    for entry in HEARTH_TOOL_CATALOG:
        if entry.status != "real":
            continue
        if not web_research_enabled and entry.name in ("search_web", "research_web_page"):
            continue
        if not reminders_enabled and entry.name in REMINDER_TOOL_NAMES:
            continue
        names.append(entry.name)
    return names


def _unavailable_categories(*, reminders_enabled: bool = False) -> list[str]:
    seen: set[str] = set()
    labels: list[str] = []
    from hearth_daemon.tools.catalog import REMINDER_TOOL_NAMES

    for entry in HEARTH_TOOL_CATALOG:
        if entry.status == "real":
            if reminders_enabled or entry.name not in REMINDER_TOOL_NAMES:
                continue
            key = "reminders"
        elif entry.name in ("send_outbound_message",):
            key = "outbound"
        elif "email" in entry.name or "mail" in entry.notes.lower():
            key = "email"
        elif "calendar" in entry.name:
            key = "calendar"
        elif "reminder" in entry.name:
            key = "reminders"
        else:
            continue
        if key in seen:
            continue
        seen.add(key)
        labels.append(_UNAVAILABLE_CATEGORY_LINES[key])
    return labels


def _merge_duplicate_capability_lines(tool_names: list[str]) -> list[str]:
    """Collapse preference/web lines so the Telegram reply stays short."""
    lines: list[str] = []
    prefs_done = False
    web_done = False
    skills_done = False
    reminders_done = False
    for name in tool_names:
        if name in ("save_preference", "list_preferences"):
            if not prefs_done:
                lines.append("Remember and recall things you tell me")
                prefs_done = True
            continue
        if name in ("search_web", "research_web_page"):
            if not web_done:
                lines.append("Look things up on the public web")
                web_done = True
            continue
        if name in ("propose_skill", "list_skills", "invoke_skill"):
            if not skills_done:
                lines.append("Work with custom skills (draft, list, run)")
                skills_done = True
            continue
        if name in (
            "add_reminder",
            "list_reminders",
            "update_reminder",
            "cancel_reminder",
            "complete_reminder",
        ):
            if not reminders_done:
                lines.append("Set and manage reminders")
                reminders_done = True
            continue
        line = _REAL_CAPABILITY_LINES.get(name)
        if line:
            lines.append(line)
    return lines


def build_capabilities_help_reply(
    *,
    web_research_enabled: bool = True,
    reminders_enabled: bool = False,
) -> str:
    """Plain-language inventory derived from the live tool catalog."""
    real_names = _real_tool_names(
        web_research_enabled=web_research_enabled,
        reminders_enabled=reminders_enabled,
    )
    available = _merge_duplicate_capability_lines(real_names)
    unavailable = _unavailable_categories(reminders_enabled=reminders_enabled)

    lines = ["I'm Hearth. Here's what I can do right now:"]
    if available:
        lines.extend(f"• {item}" for item in available)
    else:
        lines.append("• (No tools are enabled yet.)")
    if unavailable:
        lines.append("")
        lines.append("Not yet:")
        lines.extend(f"• {item}" for item in unavailable)
    ask_bits = ["remember something", "find a file on your Mac"]
    if web_research_enabled:
        ask_bits.append("look something up on the web")
    lines.append("")
    if len(ask_bits) == 1:
        lines.append(f"Ask me to {ask_bits[0]}.")
    elif len(ask_bits) == 2:
        lines.append(f"Ask me to {ask_bits[0]}, or {ask_bits[1]}.")
    else:
        lines.append(f"Ask me to {', '.join(ask_bits[:-1])}, or {ask_bits[-1]}.")
    return "\n".join(lines)