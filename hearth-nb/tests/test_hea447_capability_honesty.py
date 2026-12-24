"""HEA-447: the capability list matches what is switched on, and replies never leak internals."""

from __future__ import annotations

import re

import pytest

import hearth_nb.capabilities_help as ch
from hearth_nb.action_verify import (
    MSG_STUB_CALENDAR,
    MSG_STUB_EMAIL,
    MSG_STUB_GENERIC,
    MSG_STUB_LISTS,
    MSG_STUB_REMINDER,
)
from hearth_nb.tools.catalog import hearth_tool_catalog

# Stubs that stay unavailable by design: no line, never listed as something Hearth can do.
_NO_LINE = frozenset({"send_outbound_message", "search_email", "gmail_read_recent", "send_email"})
_INTERNAL = re.compile(r"HEARTH_|\.json|\bMCP\b|_enabled|\b[a-z]+_[a-z_]+\(|mcp-servers", re.IGNORECASE)


def _tool_names() -> list[str]:
    return [e.name for e in hearth_tool_catalog()]


def _offer_only(monkeypatch: pytest.MonkeyPatch, offered: set[str]) -> None:
    monkeypatch.setattr(ch, "tool_name_offered_to_model", lambda name: name in offered)
    monkeypatch.setattr("hearth_nb.tools.file_search.file_search_enabled", lambda: True)


def test_every_offerable_tool_has_a_help_line() -> None:
    missing = [n for n in _tool_names() if n not in ch._CAPABILITY_LINES and n not in _NO_LINE]
    assert missing == [], f"add a plain-language line in capabilities_help for: {missing}"


@pytest.mark.parametrize("tool", sorted(ch._CAPABILITY_LINES))
def test_line_listed_only_when_its_tool_is_on(tool: str, monkeypatch: pytest.MonkeyPatch) -> None:
    line = ch._CAPABILITY_LINES[tool]
    _offer_only(monkeypatch, {tool})
    assert f"• {line}" in ch.build_capabilities_help_reply(web_research_enabled=True)
    _offer_only(monkeypatch, set())
    assert f"• {line}" not in ch.build_capabilities_help_reply(web_research_enabled=True)


def test_nothing_on_says_no_tools_and_nothing_is_claimed(monkeypatch: pytest.MonkeyPatch) -> None:
    _offer_only(monkeypatch, set())
    reply = ch.build_capabilities_help_reply(web_research_enabled=False)
    assert "No tools are enabled yet" in reply
    assert not any(f"• {line}" in reply for line in set(ch._CAPABILITY_LINES.values()))


@pytest.mark.parametrize("on", [True, False])
def test_help_never_names_flags_tools_or_files(on: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    _offer_only(monkeypatch, set(_tool_names()) if on else set())
    reply = ch.build_capabilities_help_reply(web_research_enabled=on)
    assert not _INTERNAL.search(reply), reply
    for name in _tool_names():
        assert name not in reply


def test_cant_do_yet_replies_name_the_capability_without_internals() -> None:
    for message, word in (
        (MSG_STUB_REMINDER, "reminder"),
        (MSG_STUB_EMAIL, "email"),
        (MSG_STUB_CALENDAR, "calendar"),
        (MSG_STUB_LISTS, "list"),
    ):
        assert word in message.lower(), message
        assert not _INTERNAL.search(message), message
        assert "yet" in message.lower() or "isn't" in message.lower() or "can't" in message.lower()
    assert not _INTERNAL.search(MSG_STUB_GENERIC)
