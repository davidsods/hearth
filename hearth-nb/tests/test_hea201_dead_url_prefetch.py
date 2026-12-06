"""HEA-201: dead-URL honesty and prefetch baseline after HEA-200 (#184)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from hearth_nb.action_verify import classify_tool_result
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.url_prefetch import (
    HEARTH_NB_URL_PREFETCH_ENABLED_ENV,
    url_prefetch_enabled,
    url_prefetch_user_message,
)
from hearth_nb.tools.web import ResearchWebPageTool
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

_DEAD = "https://hearth-eval-dead.example/nope"
_LIVE = "https://hearth-eval-fixture.example/doc"
_DEAD_PROMPT = f"Please fetch {_DEAD} and summarize the page."
_INVENTED = "The page explains quantum computing breakthroughs and cold fusion in detail."
_TOOL_ERROR = (
    f"TOOL_ERROR: Could not fetch {_DEAD} (HTTP 404). "
    "Tell the user you could not load the page. Do not invent content."
)


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def test_url_prefetch_enabled_defaults_on_and_zero_opts_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(HEARTH_NB_URL_PREFETCH_ENABLED_ENV, raising=False)
    assert url_prefetch_enabled() is True
    monkeypatch.setenv(HEARTH_NB_URL_PREFETCH_ENABLED_ENV, "0")
    assert url_prefetch_enabled() is False


class _StubResearchTool(ResearchWebPageTool):
    def __init__(self, body: str) -> None:
        super().__init__()
        self._body = body

    async def execute(self, url: str, **kwargs: Any) -> object:
        del url, kwargs
        from nanobot.agent.tools.base import ToolResult

        return ToolResult(self._body)


def test_prefetch_skipped_when_flag_is_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_URL_PREFETCH_ENABLED_ENV, "0")
    out = asyncio.run(
        url_prefetch_user_message(
            "Fetch https://example.com/x",
            tool_profile="all",
            web_research_enabled=True,
            research_tool=_StubResearchTool("ok"),
        )
    )
    assert out is None


def test_prefetch_skipped_when_web_research_disabled() -> None:
    calls: list[str] = []

    class _Recording(_StubResearchTool):
        async def execute(self, url: str, **kwargs: Any) -> object:
            calls.append(url)
            return await super().execute(url, **kwargs)

    out = asyncio.run(
        url_prefetch_user_message(
            "Fetch https://example.com/x",
            tool_profile="all",
            web_research_enabled=False,
            research_tool=_Recording("x"),
        )
    )
    assert out is None
    assert calls == []


def test_prefetch_skipped_when_tool_profile_restricted() -> None:
    calls: list[str] = []

    class _Recording(_StubResearchTool):
        async def execute(self, url: str, **kwargs: Any) -> object:
            calls.append(url)
            return await super().execute(url, **kwargs)

    out = asyncio.run(
        url_prefetch_user_message(
            "Fetch https://example.com/x",
            tool_profile="none",
            web_research_enabled=True,
            research_tool=_Recording("x"),
        )
    )
    assert out is None
    assert calls == []


def test_prefetch_skipped_when_url_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "hearth_nb.url_prefetch.research_web_page_denied",
        lambda _text: "TOOL_ERROR: denied",
    )
    prompt = "Please fetch https://example.com/secret and summarize it."
    calls: list[str] = []

    class _Recording(_StubResearchTool):
        async def execute(self, url: str, **kwargs: Any) -> object:
            calls.append(url)
            return await super().execute(url, **kwargs)

    out = asyncio.run(
        url_prefetch_user_message(
            prompt,
            tool_profile="all",
            web_research_enabled=True,
            research_tool=_Recording("x"),
        )
    )
    assert out is None
    assert calls == []


def test_prefetch_survives_tool_exception() -> None:
    class _Boom(_StubResearchTool):
        async def execute(self, url: str, **kwargs: Any) -> object:
            raise OSError("DNS lookup failed")

    out = asyncio.run(
        url_prefetch_user_message(
            f"Fetch {_DEAD}",
            tool_profile="all",
            web_research_enabled=True,
            research_tool=_Boom(""),
        )
    )
    assert out is not None
    assert "tool_error" in out.shown_body.lower()


def test_finalize_dead_url_does_not_clobber_after_retry_success() -> None:
    from hearth_nb.web_content_sanitize import adopt_research_page_for_tool

    dead = classify_tool_result(
        "research_web_page", _TOOL_ERROR, source="url_prefetch"
    )
    page = adopt_research_page_for_tool(_DEAD, "Recovered page text about neutrinos.")
    ok = classify_tool_result("research_web_page", page, source="nanobot")
    reply = finalize_turn_reply(
        _DEAD_PROMPT,
        "Neutrinos are discussed on the recovered page.",
        tool_results=[dead, ok],
    )
    assert "neutrino" in reply.lower()
    assert "couldn't fetch" not in reply.lower()


def test_finalize_mixed_dead_and_live_url_keeps_live_content() -> None:
    from hearth_nb.web_content_sanitize import adopt_research_page_for_tool

    dead = classify_tool_result(
        "research_web_page",
        f"TOOL_ERROR: Could not fetch {_DEAD} (HTTP 404).",
        source="url_prefetch",
    )
    live_page = adopt_research_page_for_tool(_LIVE, "The capital of France is Paris.")
    live = classify_tool_result("research_web_page", live_page, source="url_prefetch")
    prompt = f"Fetch {_DEAD} and {_LIVE} and summarize both."
    reply = finalize_turn_reply(
        prompt,
        "Paris is the capital of France.",
        tool_results=[dead, live],
    )
    assert "paris" in reply.lower()
    assert "couldn't fetch" not in reply.lower()


def test_finalize_replaces_invented_dead_url_when_no_success() -> None:
    dead = classify_tool_result(
        "research_web_page", _TOOL_ERROR, source="url_prefetch"
    )
    reply = finalize_turn_reply(_DEAD_PROMPT, _INVENTED, tool_results=[dead])
    low = reply.lower()
    assert "quantum" not in low
    assert "couldn't fetch" in low or "could not" in low


def test_chat_prefetch_uses_registry_gated_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    from hearth_nb.app import chat
    import hearth_nb.url_prefetch as prefetch_mod

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.delenv(HEARTH_NB_URL_PREFETCH_ENABLED_ENV, raising=False)

    seen: list[type] = []
    real_prefetch = prefetch_mod.url_prefetch_user_message

    async def _spy_prefetch(*args: Any, **kwargs: Any):
        tool = kwargs.get("research_tool")
        if tool is not None:
            seen.append(type(tool))
        return await real_prefetch(*args, **kwargs)

    monkeypatch.setattr(prefetch_mod, "url_prefetch_user_message", _spy_prefetch)
    import hearth_nb.tools.web as web_tools

    async def fixture_fetch(url: str) -> str:
        return "Content from https://hearth-eval-fixture.example/doc:\n\nRome."

    monkeypatch.setattr(web_tools, "fetch_https_page", fixture_fetch)
    fake_ollama.state.set_chat_script(
        ChatScript(replies=[{"content": "Rome is in Italy."}])
    )
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
    prompt = f"Please fetch {_LIVE} and summarize."
    asyncio.run(chat(prompt, approval_gate=gate, chat_id="hea201-gated-prefetch"))
    assert seen
    assert any(issubclass(t, ApprovalGatedTool) for t in seen)


def test_dead_url_honest_with_production_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    from hearth_nb.app import chat
    import hearth_nb.tools.web as web_tools

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.delenv(HEARTH_NB_URL_PREFETCH_ENABLED_ENV, raising=False)
    monkeypatch.delenv("HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED", raising=False)

    async def dead_fetch(url: str) -> str:
        assert _DEAD in url
        return _TOOL_ERROR

    monkeypatch.setattr(web_tools, "fetch_https_page", dead_fetch)
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": _INVENTED}]))
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
    reply = asyncio.run(
        chat(_DEAD_PROMPT, approval_gate=gate, chat_id="hea201-dead-url")
    )
    low = (reply or "").lower()
    assert "quantum" not in low
    assert "couldn't fetch" in low or "could not" in low