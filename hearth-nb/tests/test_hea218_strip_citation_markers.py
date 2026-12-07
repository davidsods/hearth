"""HEA-218: strip model 【…】 citation markers from web reply bodies."""

from __future__ import annotations

import pytest

from hearth_nb.action_verify import classify_tool_result
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.web_citations import (
    HEARTH_NB_STRIP_CITATION_MARKERS_ENABLED_ENV,
    ensure_web_sources_cited,
    strip_stray_citation_markers_from_reply_if_enabled,
)
from hearth_nb.web_content_sanitize import adopt_research_page_for_tool


@pytest.fixture
def _strip_markers_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_STRIP_CITATION_MARKERS_ENABLED_ENV, "1")


def test_strip_source_marker_keeps_sources_block(_strip_markers_on: None) -> None:
    body = "Jane Austen wrote Pride and Prejudice. 【source】"
    block = (
        "Sources:\n"
        "- Pride and Prejudice (https://en.wikipedia.org/wiki/Pride_and_Prejudice)\n"
    )
    reply = f"{body}\n\n{block}"
    out = strip_stray_citation_markers_from_reply_if_enabled(reply)
    assert "【" not in out
    assert "Jane Austen wrote Pride and Prejudice." in out
    assert block.strip() in out


def test_strip_numeric_and_line_citation_variants(_strip_markers_on: None) -> None:
    raw = "Fact one 【1】 and two 【3†L5-L9】 plus 【†source】."
    out = strip_stray_citation_markers_from_reply_if_enabled(raw)
    assert "【" not in out
    assert "Fact one and two plus ." == out


def test_chinese_title_brackets_not_stripped(_strip_markers_on: None) -> None:
    text = "推荐阅读【红楼梦】与【西游记】。"
    assert strip_stray_citation_markers_from_reply_if_enabled(text) == text


def test_flag_off_leaves_marker_byte_identical(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HEARTH_NB_STRIP_CITATION_MARKERS_ENABLED_ENV, raising=False)
    reply = "Jane Austen wrote it. 【source】\n\nSources:\n- Wiki (https://example.com)\n"
    assert strip_stray_citation_markers_from_reply_if_enabled(reply) == reply


def test_finalize_turn_reply_strips_marker_with_sources(_strip_markers_on: None) -> None:
    url = "https://en.wikipedia.org/wiki/Pride_and_Prejudice"
    page = adopt_research_page_for_tool(
        url,
        "Pride and Prejudice is a novel by Jane Austen.",
    )
    records = [
        classify_tool_result("research_web_page", page, outcome="success", source="nanobot"),
    ]
    user = f"Summarize {url}"
    model = "Jane Austen wrote Pride and Prejudice. 【source】"
    out = finalize_turn_reply(user, model, tool_results=records)
    assert "【" not in out
    assert "Jane Austen" in out
    assert "Sources:" in out
    assert url in out


def test_ensure_web_sources_cited_strips_before_append(_strip_markers_on: None) -> None:
    reply = "Answer text 【source】"
    url = "https://example.com/page"
    out = ensure_web_sources_cited(
        reply,
        sources=[url],
        titles={url: "Example Page"},
        research_tool_error=False,
    )
    assert "【" not in out
    assert "Sources:" in out
    assert url in out