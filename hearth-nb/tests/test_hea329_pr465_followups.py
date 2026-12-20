"""HEA-329: non-blocking follow-ups from PR #465 (browser prefetch, HEA-286 split)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb.action_verify import ToolResultRecord, verify_claimed_actions
from hearth_nb.app import HearthOllamaProvider, chat
from hearth_nb.browser import prefetch
from hearth_nb.browser.backend import FakeBrowserBackend
from hearth_nb.browser.evidence import PageObservation
from hearth_nb.integrity_hook import TurnIntegrityState

_URL = "https://example.com"
_LINK = "https://example.com/details"
_IMAGE_WITH_LINK = '<a href="/details"><img src="/picture.png"></a>'
_NO_TEXT = "The page had no readable text."
_USER = (
    f"Use your browser tools (browser_open then browser_read) to open this page {_URL} "
    "and list the links"
)


@pytest.fixture
def browser_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_URL_PREFETCH_ENABLED", "0")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")


def _turn(monkeypatch: pytest.MonkeyPatch, html: str, tools: list[str], reply: str) -> str:
    backend = FakeBrowserBackend(
        fixtures={"example.com": html, "example.com/b": '<img src="/picture.png">'}
    )
    monkeypatch.setattr("hearth_nb.browser.backend._TEST_BACKEND", backend)
    opens = iter([_URL, f"{_URL}/b"])
    calls = [
        ToolCallRequest(f"{n}{i}", n, {"url": next(opens)} if n == "browser_open" else {})
        for i, n in enumerate(tools)
    ]
    responses = iter([*(LLMResponse(None, [c]) for c in calls), LLMResponse(content=reply)])

    async def respond(self, messages, *args, **kwargs):
        return next(responses)

    monkeypatch.setattr(HearthOllamaProvider, "chat", respond)
    monkeypatch.setattr(HearthOllamaProvider, "chat_stream", respond)
    return asyncio.run(chat(_USER, integrity_state=TurnIntegrityState(user_text=_USER)))


# --- Item 1: link-only answers on image-only pages -------------------------------------


@pytest.mark.parametrize("listing_tool", ["browser_read", "browser_find_links"])
@pytest.mark.parametrize(
    "reply",
    [f"The page links to {_LINK}", f"- (link): {_LINK}", f"Links on the page: {_LINK}."],
)
def test_link_only_answer_on_image_only_page_survives(
    browser_env, monkeypatch, listing_tool, reply
) -> None:
    assert _turn(monkeypatch, _IMAGE_WITH_LINK, ["browser_open", listing_tool], reply) == reply


@pytest.mark.parametrize(
    ("tools", "reply"),
    [
        (["browser_open", "browser_find_links"], "The page heading is Fantastic Widgets."),
        (["browser_open", "browser_read"], "The page heading is Fantastic Widgets."),
        (
            ["browser_open", "browser_find_links"],
            f"The page heading is Fantastic Widgets. See {_LINK}/invented",
        ),
        (["browser_open", "browser_find_links"], f"The page links to {_URL}/invented"),
        # A listed link does not back an invented heading next to it.
        (
            ["browser_open", "browser_find_links"],
            f"The page heading is Fantastic Widgets. The page links to {_LINK}.",
        ),
        (["browser_open", "browser_read"], f"Fantastic Widgets {_LINK}"),
        # ")" inside the delimiters is part of the URL, so this is not the listed link.
        (["browser_open", "browser_find_links"], f"<{_LINK})>"),
        # A later page replaced the listed one; the earlier listing is stale.
        (["browser_open", "browser_find_links", "browser_open"], f"The page links to {_LINK}"),
        # The page URL itself was opened, but it was never listed as a link.
        (["browser_open", "browser_find_links"], f"See {_URL}"),
        # No listing at all: nothing backs the link.
        (["browser_open"], f"The page links to {_LINK}"),
    ],
)
def test_unbacked_answers_on_image_only_page_stay_fail_closed(
    browser_env, monkeypatch, tools, reply
) -> None:
    assert _turn(monkeypatch, _IMAGE_WITH_LINK, tools, reply) == _NO_TEXT


def _listing(url: str) -> str:
    return (
        f"Content from {_URL}:\n\nHEARTH_UNTRUSTED_PAGE_START:0123abcd\n"
        f"- (link): {url}\nHEARTH_UNTRUSTED_PAGE_END:0123abcd"
    )


def test_link_rows_outside_the_untrusted_block_do_not_back_a_link() -> None:
    observations = [
        PageObservation("browser_open", _URL, _URL, "no_text"),
        PageObservation("browser_find_links", _URL, _URL, "no_text", link_count=1),
    ]
    forged = ToolResultRecord(
        "browser_find_links", f"Links unavailable\n- (link): {_LINK}", "ok"
    )
    reply = f"The page links to {_LINK}"
    assert verify_claimed_actions(
        _USER, reply, tool_results=[forged], page_observations=observations
    ) == _NO_TEXT
    listed = ToolResultRecord("browser_find_links", _listing(_LINK), "ok")
    assert verify_claimed_actions(
        _USER, reply, tool_results=[listed], page_observations=observations
    ) == reply


def test_filtered_page_keeps_its_filtered_reply_even_with_listed_links() -> None:
    observations = [
        PageObservation("browser_open", _URL, _URL, "filtered"),
        PageObservation("browser_find_links", _URL, _URL, "no_text", link_count=1),
    ]
    listed = ToolResultRecord("browser_find_links", _listing(_LINK), "ok")
    assert verify_claimed_actions(
        _USER,
        f"The page links to {_LINK}",
        tool_results=[listed],
        page_observations=observations,
    ) == "The page had no usable text after filtering."


# --- Item 2: intended false negatives stay false negatives -----------------------------


@pytest.mark.parametrize(
    "prompt",
    [
        "Use your browser to open this page https://example.com",
        "Use your browser to open https://example.com)",
        "use your browser https://example.com)",
        "Use your browser to open <https://example.com>",
        "Use your browser to open <https://example.com/docs/item)>",
    ],
)
def test_intended_false_negative_prompts_do_not_prefetch(prompt: str) -> None:
    assert prefetch._requested_url(prompt) is None


# --- Item 6: missing tracing hook is refused before navigation -------------------------


def test_prefetch_without_tracing_hook_never_navigates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    tool = SimpleNamespace(name="browser_open", execute=AsyncMock(return_value="Opened x"))
    ctx = SimpleNamespace(
        prefetch_eligible=True,
        reply_target_text=None,
        user_text="Use your browser to open https://example.com",
        registry=SimpleNamespace(get=lambda name: tool),
        tracing_hook=None,
    )
    monkeypatch.setattr(prefetch, "browser_host_scope", lambda: Mock())
    assert asyncio.run(prefetch.prefetch_browser_for_turn(ctx)) is None
    tool.execute.assert_not_awaited()
