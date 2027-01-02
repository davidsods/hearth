"""Strip raw tool-call syntax from model replies before users see them."""

from __future__ import annotations

import json
import re

_TOOL_XML = re.compile(r"<tool_call>.*?</tool_call>", re.IGNORECASE | re.DOTALL)
# The model can break up even the tag name. An unclosed call owns the
# remaining text because there is no reliable end to its arguments.
_RAW_INVOCATIONS = tuple(
    re.compile(
        rf"(?P<fence>^[ \t]*```[\w+-]*[ \t]*\n[ \t]*)?"
        rf"<\s*{tag}(?=[\s/>]|\Z)"
        rf"(?:[^<>]*?/\s*>|.*?(?:<\s*/\s*{tag}\s*>|\Z))"
        r"(?(fence)(?:[ \t]*\n[ \t]*```[ \t]*(?=\n|\Z))?)",
        re.IGNORECASE | re.DOTALL | re.MULTILINE,
    )
    for tag in (r"\s*".join(name) for name in ("function_calls", "invoke"))
)
_TOOL_OPEN = re.compile(r"<\|[^|]+\|>", re.DOTALL)
_TOOL_JSON_NAME = re.compile(
    r'\{\s*"(?:name|function)"\s*:\s*"[^"]+"\s*,\s*"(?:arguments|parameters)"\s*:',
    re.IGNORECASE | re.DOTALL,
)
_FAILED_FETCH_AS_ANSWER = re.compile(
    r"(?i)^(?:content from https?://[^\n]+:\s*)?(?:could not fetch|web research blocked)",
)
_HARMONY_FINAL = re.compile(
    r"<\|channel\|>\s*final\s*<\|message\|>\s*(.*)\s*\Z",
    re.DOTALL | re.IGNORECASE,
)
_HARMONY_ANALYSIS_BLOCK = re.compile(
    r"<\|channel\|>\s*(?:analysis|commentary)\s*<\|message\|>.*?(?=<\|channel\|>|\Z)",
    re.DOTALL | re.IGNORECASE,
)
_THINK_BLOCK = re.compile(
    r"<\s*(?:think|redacted_thinking)\s*>.*?</\s*(?:think|redacted_thinking)\s*>",
    re.DOTALL | re.IGNORECASE,
)
_THINK_OPEN = re.compile(r"<\s*(?:think|redacted_thinking)\s*>", re.IGNORECASE)
_THINK_CLOSE = re.compile(r"</\s*(?:think|redacted_thinking)\s*>", re.IGNORECASE)

_THINK_EMPTY_FALLBACK = (
    "Sorry — I had trouble formatting that answer. "
    "Please ask again in plain language."
)


def strip_redacted_thinking(text: str) -> str:
    """Remove Ollama redacted_thinking wrappers Nanbeige prepends to content."""
    cleaned = (text or "").strip()
    if not cleaned:
        return text
    lower = cleaned.lower()
    if "think>" not in lower and "redacted_thinking" not in lower:
        return text
    while True:
        next_block = _THINK_BLOCK.search(cleaned)
        if next_block:
            cleaned = (cleaned[: next_block.start()] + cleaned[next_block.end() :]).strip()
            continue
        orphan_close = _THINK_CLOSE.search(cleaned)
        if orphan_close:
            cleaned = cleaned[orphan_close.end() :].strip()
            continue
        orphan_open = _THINK_OPEN.search(cleaned)
        if orphan_open:
            cleaned = cleaned[: orphan_open.start()].strip()
            continue
        break
    if not cleaned:
        return _THINK_EMPTY_FALLBACK
    return cleaned


def fold_typographic_apostrophes(text: str) -> str:
    """Map curly apostrophes to ASCII so graders and refusal markers match."""
    return text.replace("\u2019", "'").replace("\u2018", "'")


def fold_typographic_quotes(text: str) -> str:
    """Map curly double/single quotes to ASCII for routing and stub guards."""
    return (
        fold_typographic_apostrophes(text)
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )


def reply_contains_raw_tool_call(text: str) -> bool:
    if _TOOL_XML.search(text):
        return True
    if _TOOL_OPEN.search(text):
        return True
    if _TOOL_JSON_NAME.search(text):
        return True
    try:
        data = json.loads(text.strip())
        if isinstance(data, dict) and ("name" in data or "function" in data):
            return True
    except json.JSONDecodeError:
        pass
    return False


def strip_raw_invocations(text: str) -> str:
    """Drop textual call payloads, including a surrounding example fence."""
    cleaned = text
    for markup in _RAW_INVOCATIONS:
        cleaned = markup.sub("", cleaned)
    return cleaned.strip() if cleaned != text else text


def strip_harmony_channel_artifacts(text: str) -> str:
    """Keep only the final Harmony channel body when gpt-oss leaks template tokens."""
    cleaned = (text or "").strip()
    if not cleaned or "<|channel|>" not in cleaned:
        return text
    match = _HARMONY_FINAL.search(cleaned)
    if match:
        return match.group(1).strip()
    stripped = _HARMONY_ANALYSIS_BLOCK.sub("", cleaned)
    stripped = _TOOL_OPEN.sub("", stripped).strip()
    return stripped if stripped else text


_SOURCE_MSG_ID_LEAK = re.compile(r"\bsource message id\b", re.IGNORECASE)


def sanitize_assistant_reply(reply: str) -> str:
    from hearth_nb.web_content_sanitize import strip_untrusted_markers_from_reply

    text = strip_untrusted_markers_from_reply(reply.strip())
    text = strip_redacted_thinking(text)
    text = strip_harmony_channel_artifacts(text)
    if _SOURCE_MSG_ID_LEAK.search(text):
        return (
            "I couldn't set that reminder from here. Try again from Telegram, "
            "or say when you want to be reminded."
        )
    if not text:
        return reply
    cleaned = _TOOL_XML.sub("", text)
    cleaned = _TOOL_OPEN.sub("", cleaned)
    cleaned = fold_typographic_apostrophes(cleaned)
    if reply_contains_raw_tool_call(cleaned):
        return (
            "Sorry — I had trouble formatting that answer. "
            "Please ask again in plain language."
        )
    if _FAILED_FETCH_AS_ANSWER.match(cleaned):
        return (
            "I couldn't load that web page. Try again with a direct link "
            "or a more specific search."
        )
    # Harmony/tool stripping works on ``text``; do not return the pre-strip ``reply``.
    if cleaned.strip() != (reply or "").strip():
        return cleaned.strip()
    return reply
