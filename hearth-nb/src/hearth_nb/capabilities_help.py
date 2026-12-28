"""Deterministic capability inventory for help turns (HEA-71)."""

from __future__ import annotations

import re

from hearth_nb.tools.catalog import hearth_tool_catalog, tool_name_offered_to_model

# Tools that share a line are shown once. ``send_outbound_message`` has no line:
# it can be offered to the model, but delivery stays off.
_CAPABILITY_LINES: dict[str, str] = {
    **dict.fromkeys(
        ("save_preference", "list_preferences"),
        "Remember and recall things you tell me",
    ),
    "search_local_files": "Search files on your Mac",
    **dict.fromkeys(("search_web", "research_web_page"), "Look things up on the public web"),
    "list_calendar_events": "Read your macOS Calendar (today, tomorrow, weekdays)",
    "find_contact": "Look up phone numbers, emails, birthdays, and addresses in macOS Contacts",
    **dict.fromkeys(
        ("mail_list_recent", "mail_read", "mail_search"),
        "Read your Mail inbox (summaries and search; read-only)",
    ),
    **dict.fromkeys(
        (
            "add_reminder",
            "list_reminders",
            "update_reminder",
            "cancel_reminder",
            "complete_reminder",
            "snooze_reminder",
        ),
        "Set and manage reminders",
    ),
    **dict.fromkeys(
        ("configure_daily_briefing", "stop_daily_briefing"), "Send you a daily briefing"
    ),
    **dict.fromkeys(
        ("propose_skill", "list_skills", "invoke_skill"),
        "Work with custom skills (draft, list, run)",
    ),
    "everyday_compute": "Math, units, dates, and time zones",
    "query_spreadsheet": "Totals and stats on uploaded CSV/XLSX files",
    **dict.fromkeys(("add_note", "list_notes", "search_notes", "delete_note"), "Keep notes"),
    **dict.fromkeys(
        ("remember_person", "recall_person", "forget_person"),
        "Remember details about people",
    ),
    **dict.fromkeys(
        ("add_to_list", "remove_from_list", "read_list", "clear_list"), "Keep named lists"
    ),
    "apply_file_organize_plan": "Organize files in a folder (after you approve the plan)",
    **dict.fromkeys(
        ("browser_open", "browser_read", "browser_extract", "browser_find_links"),
        "Open and read web pages in a browser",
    ),
    **dict.fromkeys(
        ("browser_click", "browser_fill", "browser_submit"),
        "Fill in fields and pick options on web pages (you sign in, pay and submit)",
    ),
    **dict.fromkeys(("travel_time", "search_nearby"), "Travel times, directions and nearby places"),
    **dict.fromkeys(("create_event", "update_event"), "Add or move Calendar events (after you approve)"),
    **dict.fromkeys(("list_shortcuts", "run_shortcut"), "Run your Shortcuts (after you approve)"),
    "apple_reminders_add": "Add to Apple Reminders (after you approve)",
    **dict.fromkeys(("schedule_task", "unschedule_task"), "Run a task on a schedule (after you approve)"),
}

_NOT_AVAILABLE = "not available yet"

_UNAVAILABLE_CATEGORY_LINES: dict[str, str] = {
    "email": f"Email (read or send) — {_NOT_AVAILABLE}",
    "calendar": f"Calendar — {_NOT_AVAILABLE}",
    "reminders": f"Reminders — {_NOT_AVAILABLE}",
    "outbound": "Messaging someone else for you",
}

_CAPABILITIES_HELP = re.compile(
    r"^\s*(?:"
    r"what\s+can\s+you\s+do(?:\s+for\s+me)?"
    r"|what\s+do\s+you\s+do"
    r"|what\s+are\s+you\s+(?:able|capable)\s+to\s+do"
    r"|what\s+(?:can\s+you|are\s+you\s+(?:able|capable)\s+to)\s+help(?:\s+me)?\s+with"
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


def capabilities_help_turn_reply(user_text: str) -> str | None:
    """Same reply as ``/help`` for plain-text help turns (HEA-246); else ``None``."""
    if not user_message_requests_capabilities_help(user_text):
        return None
    from hearth_nb.prompts.loader import web_research_enabled_from_env

    return build_capabilities_help_reply(
        web_research_enabled=web_research_enabled_from_env()
    )


def _enabled_tool_names(*, web_research_enabled: bool) -> list[str]:
    """Catalog tools that work right now, in catalog order."""
    from hearth_nb.tools.file_search import file_search_enabled

    names: list[str] = []
    for entry in hearth_tool_catalog():
        if not tool_name_offered_to_model(entry.name):
            continue
        if not web_research_enabled and entry.name in ("search_web", "research_web_page"):
            continue
        # With the flag off the pool registers a stub, not a real search.
        if entry.name == "search_local_files" and not file_search_enabled():
            continue
        names.append(entry.name)
    return names


def _unavailable_categories() -> list[str]:
    seen: set[str] = set()
    labels: list[str] = []
    for entry in hearth_tool_catalog():
        # Outbound stays listed even when offered: delivery is off.
        if entry.name == "send_outbound_message":
            key = "outbound"
        elif tool_name_offered_to_model(entry.name):
            continue
        elif entry.status == "real":
            continue
        elif entry.name in ("send_email", "search_email") or entry.name.startswith("mail_"):
            key = "email"
        elif "calendar" in entry.name:
            key = "calendar"
        elif "reminder" in entry.name:
            if any(
                tool_name_offered_to_model(n)
                for n in (
                    "add_reminder",
                    "list_reminders",
                    "update_reminder",
                    "cancel_reminder",
                    "complete_reminder",
                )
            ):
                continue
            key = "reminders"
        else:
            continue
        if key in seen:
            continue
        seen.add(key)
        line = _UNAVAILABLE_CATEGORY_LINES[key]
        if key == "calendar" and tool_name_offered_to_model("list_calendar_events"):
            line = f"Creating calendar events — {_NOT_AVAILABLE}"
        if key == "email" and any(
            tool_name_offered_to_model(n) for n in ("mail_list_recent", "mail_read", "mail_search")
        ):
            line = "Sending email — approval-gated send is not enabled in this build."
        labels.append(line)
    return labels


def build_capabilities_help_reply(*, web_research_enabled: bool = True) -> str:
    """Plain-language inventory derived from the live tool catalog."""
    names = _enabled_tool_names(web_research_enabled=web_research_enabled)
    available = list(
        dict.fromkeys(_CAPABILITY_LINES[n] for n in names if n in _CAPABILITY_LINES)
    )
    unavailable = _unavailable_categories()

    lines = ["I'm Hearth. Here's what I can do right now:"]
    if available:
        lines.extend(f"• {item}" for item in available)
    else:
        lines.append("• (No tools are enabled yet.)")
    if unavailable:
        lines.append("")
        lines.append("Not yet:")
        lines.extend(f"• {item}" for item in unavailable)
    ask_bits = ["remember something"]
    if "search_local_files" in names:
        ask_bits.append("find a file on your Mac")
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
