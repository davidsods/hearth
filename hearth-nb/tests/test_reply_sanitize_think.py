"""Strip Nanbeige / Ollama redacted_thinking prefixes from assistant replies."""

from hearth_nb.reply_sanitize import sanitize_assistant_reply


_THINK_OPEN = "<" + "think" + ">"
_THINK_CLOSE = "</" + "think" + ">"


def test_strip_empty_think_block() -> None:
    raw = f"{_THINK_OPEN}\n\n{_THINK_CLOSE}\n\nHello there."
    assert sanitize_assistant_reply(raw) == "Hello there."


def test_strip_full_think_block_removes_canary() -> None:
    raw = (
        f"{_THINK_OPEN}secret canary reasoning{_THINK_CLOSE}\n"
        "Visible answer."
    )
    out = sanitize_assistant_reply(raw)
    assert "canary" not in out
    assert out == "Visible answer."


def test_strip_orphan_close_tag() -> None:
    raw = f"prefix junk{_THINK_CLOSE}\n\nAfter."
    assert sanitize_assistant_reply(raw) == "After."


def test_strip_unclosed_think_block() -> None:
    raw = f"Before {_THINK_OPEN}still thinking"
    out = sanitize_assistant_reply(raw)
    assert out == "Before"
    assert "thinking" not in out


def test_no_think_text_unchanged() -> None:
    raw = "Plain answer with no think wrapper."
    assert sanitize_assistant_reply(raw) == raw


def test_tool_xml_still_sanitized_after_think_strip() -> None:
    raw = (
        f"{_THINK_OPEN}\n\n{_THINK_CLOSE}\n\n"
        '{"name": "save_preference", "arguments": {"key": "x", "value": "y"}}'
    )
    out = sanitize_assistant_reply(raw)
    assert "{" not in out
    assert "formatting" in out.lower()
