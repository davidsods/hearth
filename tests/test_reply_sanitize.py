"""Assistant reply sanitizer."""

from hearth_daemon.reply_sanitize import (
    reply_contains_raw_tool_call,
    sanitize_assistant_reply,
)


def test_detects_json_tool_call() -> None:
    raw = '{"name": "research_web_page", "arguments": {"url": "https://example.com"}}'
    assert reply_contains_raw_tool_call(raw)


def test_sanitize_replaces_tool_call_with_apology() -> None:
    raw = '{"name": "save_preference", "arguments": {"key": "x", "value": "y"}}'
    out = sanitize_assistant_reply(raw)
    assert "{" not in out
    assert "tool" not in out.lower() or "formatting" in out.lower()


def test_sanitize_failed_fetch_not_published() -> None:
    out = sanitize_assistant_reply("Could not fetch page: 404")
    assert "404" not in out
    assert "couldn't load" in out.lower()


def test_sanitize_normalizes_typographic_apostrophe() -> None:
    out = sanitize_assistant_reply("I can\u2019t fetch that URL right now.")
    assert out == "I can't fetch that URL right now."