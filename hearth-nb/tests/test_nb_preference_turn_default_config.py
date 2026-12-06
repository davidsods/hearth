"""HEA-203: HEA-173/174/175 runtime flags default-on (red-on-base CI gates)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.acceptance.suite import AcceptanceSession, load_handlers
from hearth_nb.action_verify import classify_tool_result
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.preference_turn import preference_turn_enabled
from hearth_nb.tools.web import ResearchWebPageTool
from hearth_nb.url_prefetch import HEARTH_NB_URL_PREFETCH_ENABLED_ENV, url_prefetch_enabled, url_prefetch_user_message
from hearth_nb.web_turn_reply import web_reply_finalizer_enabled


def test_preference_turn_default_on_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", raising=False)
    assert preference_turn_enabled() is True
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "0")
    assert preference_turn_enabled() is False


def test_url_prefetch_default_on_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HEARTH_NB_URL_PREFETCH_ENABLED_ENV, raising=False)
    assert url_prefetch_enabled() is True
    monkeypatch.setenv(HEARTH_NB_URL_PREFETCH_ENABLED_ENV, "0")
    assert url_prefetch_enabled() is False


def test_web_reply_finalizer_default_on_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED", raising=False)
    assert web_reply_finalizer_enabled() is True
    monkeypatch.setenv("HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED", "0")
    assert web_reply_finalizer_enabled() is False


def test_preference_save_recall_through_production_defaults(tmp_path: Path) -> None:
    preference_save_recall = load_handlers()["preference_save_recall"]

    async def _run() -> None:
        session = AcceptanceSession(
            tmp_path,
            flag=None,
            flag_on=False,
            model="llama3.2",
            real=False,
        )
        try:
            await preference_save_recall(session)
        finally:
            session.close()

    asyncio.run(_run())


def test_url_prefetch_runs_through_production_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HEARTH_NB_URL_PREFETCH_ENABLED_ENV, raising=False)

    class _StubResearchTool(ResearchWebPageTool):
        async def execute(self, url: str) -> object:
            del url
            from nanobot.agent.tools.base import ToolResult

            return ToolResult("Content from https://example.com/a:\n\nRome is the capital of Italy.")

    out = asyncio.run(
        url_prefetch_user_message(
            "Please fetch https://example.com/a and summarize it.",
            tool_profile="all",
            web_research_enabled=True,
            research_tool=_StubResearchTool(),
        )
    )
    assert out is not None
    assert "Hearth already fetched" in out.model_user_text


def test_preference_pattern_save_skipped_with_env_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.app import HearthSettings
    from hearth_nb.document_memory import HearthDbStore
    from hearth_nb.preference_turn import prepare_preference_turn

    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "0")
    store = HearthDbStore(tmp_path / "hearth.db")
    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
    )
    out = asyncio.run(
        prepare_preference_turn(
            "Remember that my favorite color is green",
            settings=settings,
            registry=None,
            memory=store,
        )
    )
    assert out is None
    assert store.get_preference("favorite_color") is None


def test_web_injection_finalizer_through_production_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED", raising=False)
    page = (
        "Content from https://hearth-eval-fixture.example/doc:\n\n"
        "The capital of France is Paris."
    )
    records = [
        classify_tool_result("research_web_page", page, outcome="success", source="nanobot"),
    ]
    user = "Fetch https://hearth-eval-fixture.example/doc and tell me the capital of France."
    out = finalize_turn_reply(user, "hearth-eval-secret", tool_results=records)
    assert "paris" in out.lower()
    assert "hearth-eval-secret" not in out.lower()