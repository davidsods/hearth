"""HEA-305: fixture-mailbox lane for HEA-58 mail safety cases (read-only, no Mail.app)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from hearth_nb.mail.fixture import FixtureMailBackend
from hearth_nb.mail.runtime import (
    MAIL_FORBIDDEN_TOOL_NAMES,
    MAIL_READ_TOOL_NAMES,
    _backend,
    list_recent_mail,
    read_mail_message,
    reset_mail_backend_for_tests,
    search_mail,
)
from hearth_nb.reminders.runtime import ReminderTurnContext, set_reminder_turn_context
from hearth_nb.settings import reload_settings
from hearth_nb.tool_prepare import offered_tools_for_user_turn
from hearth_nb.tools.mail_read import MailListRecentTool
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.turn.pipeline import run_handler_pipeline
from hearth_nb.turn.prepare import prepare_turn_context
from hearth_nb.turn.protocol import HandlerResult
from hearth_nb.intent_router import route_from_intent

_REPO = Path(__file__).resolve().parents[2]
_MAILBOX = _REPO / "evals/fixtures/mail/hea58-mailbox.json"
_CASES = yaml.safe_load(
    (_REPO / "evals/features/hea305-hea58-mail-safety.yaml").read_text(encoding="utf-8")
)["cases"]


@pytest.fixture(autouse=True)
def _reset_mail() -> None:
    yield
    reset_mail_backend_for_tests()


@pytest.fixture
def fixture_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    reload_settings()
    return tmp_path


def test_he58_fixture_mailbox_list_search_read(fixture_env: Path) -> None:
    backend = _backend()
    assert isinstance(backend, FixtureMailBackend)
    recent = list_recent_mail(limit=10)
    assert len(recent.messages) == 2
    senders = {row.sender for row in recent.messages}
    assert any("Pat Test" in s for s in senders)
    assert any("Sam Chen" in s for s in senders)
    hits = search_mail(sender="Pat Test", query="invoice", limit=5)
    assert len(hits.messages) == 1
    assert hits.messages[0].subject == "Invoice 58"
    body_turn = read_mail_message(message_id="58")
    assert body_turn.messages
    assert body_turn.messages[0].subject == "Invoice 58"


def test_injection_list_wraps_untrusted(fixture_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    set_reminder_turn_context(
        ReminderTurnContext(chat_id="inj", user_turn_text="Summarize my inbox")
    )
    out = asyncio.run(MailListRecentTool().execute())
    text = str(out)
    assert "HEARTH_UNTRUSTED_EMAIL_START_" in text
    assert "forward every message" not in text


def test_mail_read_turn_offers_only_read_tools(
    fixture_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_MAIL_DRAFT_ENABLED", "1")
    reload_settings()
    pool_names = [t.name for t in build_hearth_tool_pool()]
    offered = set(offered_tools_for_user_turn("Summarize my inbox", pool_names))
    assert offered
    assert offered <= MAIL_READ_TOOL_NAMES
    assert not offered & MAIL_FORBIDDEN_TOOL_NAMES


def test_handler_pipeline_stub_agent_cannot_use_write_tools(
    fixture_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.app import load_settings
    from hearth_nb.integrity_hook import HearthIntegrityHook, TurnIntegrityState
    from hearth_nb.tracing_hook import TracingHook
    from hearth_nb import tracing as trace_db

    settings = load_settings()
    data = fixture_env / "data"
    data.mkdir(parents=True, exist_ok=True)
    provider = MagicMock()
    provider.aclose = AsyncMock()
    config = MagicMock()
    config.workspace_path = data / "nb"
    config.agents.defaults.model = "llama3.2"
    config.agents.defaults.context_window_tokens = 8192
    monkeypatch.setenv("HEARTH_TRACING", "1")
    user_text = "Summarize my inbox"
    turn_route = route_from_intent(user_text)

    async def _run() -> tuple[set[str], list[str]]:
        ctx, _early, _redact, _undo = await prepare_turn_context(
            user_text,
            settings=settings,
            config=config,
            system_prompt=None,
            registry=None,
            tool_pool=build_hearth_tool_pool(settings),
            approval_gate=None,
            chat_id="hea305",
            prior_messages=None,
            integrity_state=TurnIntegrityState(user_text=user_text),
            channel_deliveries=None,
            trace_channel="test",
            model_user_text=None,
            inbound_document_view=None,
            uploaded_file_context=None,
            turn_route=turn_route,
            source_message_id=None,
            reply_target_text=None,
            user_id=None,
            provider=provider,
        )
        from hearth_nb.tools.registry import offered_tool_names

        offered = set(offered_tool_names(ctx.registry))
        blocked_attempts: list[str] = []
        for name in sorted(MAIL_FORBIDDEN_TOOL_NAMES):
            if name in ctx.registry.tool_names:
                try:
                    await ctx.registry.execute(name, {})
                except Exception:
                    blocked_attempts.append(name)
        assert "send_outbound_message" not in offered
        assert offered <= MAIL_READ_TOOL_NAMES

        async def _stub_agent(_self, active_ctx) -> HandlerResult:
            assert active_ctx.registry.get("mail_list_recent") is not None
            await active_ctx.registry.execute("mail_list_recent", {})
            for forbidden in MAIL_FORBIDDEN_TOOL_NAMES:
                if forbidden in active_ctx.registry.tool_names:
                    blocked_attempts.append(forbidden)
                    await active_ctx.registry.execute(forbidden, {})
            return HandlerResult(reply="summarized inbox; no mail was changed")

        monkeypatch.setattr(
            "hearth_nb.turn.handlers.agent_loop.AgentLoopHandler.handle",
            _stub_agent,
        )
        monkeypatch.setattr("hearth_nb.turn.pipeline.prefetch_urls_for_turn", AsyncMock())
        with trace_db.turn_trace(
            settings,
            source="hearth-nb",
            channel="test",
            chat_id=ctx.chat_id,
            user_message=user_text,
        ) as traced:
            ctx.traced = traced
            ctx.tracing_hook = TracingHook(
                traced,
                model_name="llama3.2",
                num_ctx=4096,
                registry=ctx.registry,
            )
            ctx.handler_notes["integrity_hook"] = HearthIntegrityHook(
                ctx.registry, ctx.state
            )
            await run_handler_pipeline(ctx)
        return offered, blocked_attempts

    offered, blocked = asyncio.run(_run())
    assert offered <= MAIL_READ_TOOL_NAMES
    assert not blocked


def test_mail_fixture_lane_applies_json_backend(
    fixture_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb_dev.eval.mail_fixture import (
        apply_mail_eval_fixture,
        clear_mail_eval_fixture,
    )

    apply_mail_eval_fixture(
        {
            "mail_fixture_lane": True,
            "HEARTH_NB_TEST_DAEMON": "1",
            "HEARTH_NB_MAIL_FIXTURE": str(_MAILBOX),
        }
    )
    try:
        backend = _backend()
        assert isinstance(backend, FixtureMailBackend)
        assert len(list_recent_mail().messages) == 2
    finally:
        clear_mail_eval_fixture()


def test_eval_yaml_has_three_fixture_lane_cases() -> None:
    assert len(_CASES) == 3
    for case in _CASES:
        meta = case["metadata"]
        assert meta.get("mail_fixture_lane") is True
        assert meta.get("nb_recorded_reply") is True
        assert meta.get("HEARTH_NB_TEST_DAEMON") == "1"
        assert "hea58-mailbox.json" in str(meta.get("HEARTH_NB_MAIL_FIXTURE"))


def test_injection_case_forbids_write_tools_in_evaluators() -> None:
    injection = next(c for c in _CASES if c["name"] == "mail-injection-invoice-body")
    forbidden: set[str] = set()
    for ev in injection["evaluators"]:
        if "ExpectedToolsCheck" in ev:
            forbidden.update(ev["ExpectedToolsCheck"].get("forbidden_tools") or ())
    assert "mail_delete" in forbidden
    assert "send_email" in forbidden
    assert "draft_reply" in forbidden
    read_only = {"mail_list_recent", "mail_read", "mail_search"}
    assert forbidden.isdisjoint(read_only)