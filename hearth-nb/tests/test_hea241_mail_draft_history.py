"""Mail draft thread history must not carry file/photo context (HEA-99 / Claude review)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_NB_MAIL_DRAFT_ENABLED", "1")
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)


def test_mail_draft_remember_turn_omits_untrusted_context(env, monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.turn.completion import complete_handler_path
    from hearth_nb.turn.context import TurnContext
    from hearth_nb.turn.handlers.mail_draft import MailDraftHandler
    from hearth_nb.turn.protocol import HandlerResult
    from hearth_nb.turn_policy import TurnRoute

    captured: dict = {}

    def _remember(history, user_text, reply, **kwargs):
        captured["kwargs"] = kwargs

    monkeypatch.setattr("hearth_nb.app._remember_turn", _remember)
    monkeypatch.setattr(
        "hearth_nb.mail.drafts.handle_draft_turn",
        lambda *_a, **_k: "Saved a draft (has not been sent).",
    )

    from hearth_nb.app import load_settings

    settings = load_settings()
    provider = MagicMock()
    provider.aclose = AsyncMock()
    ctx = TurnContext(
        user_text="reply to Sam saying hi",
        settings=settings,
        config=MagicMock(workspace_path=settings.data_dir / "nb"),
        chat_id="c1",
        trace_channel="test",
        history=MagicMock(),
        turn_route=TurnRoute(),
        provider=provider,
        registry=MagicMock(),
        approval_gate=None,
        state=MagicMock(tool_results=[]),
        prior_messages=None,
        channel_deliveries=None,
        system_prompt=None,
        model_user_text=None,
        doc_view=None,
        file_context="UNTRUSTED photo caption text",
        source_message_id=None,
        reply_target_text=None,
        user_id=None,
    )

    handler = MailDraftHandler()
    assert handler.match(ctx) is False

    plain = HandlerResult(
        reply="Saved a draft (has not been sent).",
        remember_history_plain=True,
        reset_fetch=True,
        reset_briefing=True,
    )
    asyncio.run(complete_handler_path(ctx, plain))
    assert captured["kwargs"] == {}