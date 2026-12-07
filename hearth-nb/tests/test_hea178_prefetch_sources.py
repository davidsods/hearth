"""HEA-178: URL-prefetch replies must carry Sources even when the model omits them."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.action_verify import classify_tool_result
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.url_prefetch import HEARTH_NB_URL_PREFETCH_ENABLED_ENV
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def test_finalize_appends_sources_for_prefetch_tool_record() -> None:
    from hearth_nb.web_content_sanitize import adopt_research_page_for_tool

    page = adopt_research_page_for_tool(
        "https://example.com/about",
        "Example Domain is for use in documentation.",
    )
    records = [
        classify_tool_result("research_web_page", page, outcome="success", source="url_prefetch"),
    ]
    user = "What does https://example.com/about say about itself?"
    model_reply = "This information came from the website itself."
    out = finalize_turn_reply(user, model_reply, tool_results=records)
    lower = out.lower()
    assert "sources:" in lower
    assert "https://example.com/about" in out
    assert "example.com" in lower


def test_chat_prefetch_reply_includes_source_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    """End-to-end nb chat: prefetch + model reply without URL -> Sources appended."""
    from hearth_nb.app import chat
    import hearth_nb.tools.web as web_tools

    monkeypatch.setenv(HEARTH_NB_URL_PREFETCH_ENABLED_ENV, "1")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")

    url = "https://hearth-eval-fixture.example/about"

    fake_ollama.state.set_chat_script(
        ChatScript(
            replies=[
                {
                    "content": (
                        "This information came from the website itself."
                    )
                }
            ]
        )
    )
    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore

    from hearth_nb.app import load_settings
    from hearth_nb.tools.pool import build_hearth_tool_pool

    settings = load_settings()
    pool = build_hearth_tool_pool(settings)
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
    chat_id = "hea178-prefetch"
    prompt = f"Please summarize {url}"
    calls: list[str] = []

    from hearth_nb.web_search_runtime import HttpsFetchResult

    async def counting_fetch(fetch_url: str) -> HttpsFetchResult:
        calls.append(fetch_url)
        assert fetch_url == url
        return HttpsFetchResult(
            ok=True,
            text="Example Domain is for use in illustrative examples in documents.",
        )

    monkeypatch.setattr(web_tools, "fetch_https_page_result", counting_fetch)
    asyncio.run(
        chat(
            prompt,
            settings=settings,
            approval_gate=gate,
            chat_id=chat_id,
            tool_pool=pool,
        )
    )
    assert calls == [url]
    assert not gate.has_pending(chat_id)
    page = (
        f"Content from {url}:\n\n"
        "Example Domain is for use in illustrative examples in documents."
    )
    reply = finalize_turn_reply(
        prompt,
        "This information came from the website itself.",
        tool_results=[
            classify_tool_result(
                "research_web_page",
                page,
                source="url_prefetch",
                research_url=url,
            )
        ],
    )
    assert "Sources:" in reply
    assert url in reply
    assert "example domain" in reply.lower()