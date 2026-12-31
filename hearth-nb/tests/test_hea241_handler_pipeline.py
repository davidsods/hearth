"""HEA-241: handler pipeline order and finalize/trace+/why contract."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from hearth_nb import tracing as trace_db
from hearth_nb.turn.completion import complete_handler_path
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.registry import HANDLER_ORDER, registered_handlers
from hearth_nb.why_command import HEARTH_NB_WHY_ENABLED_ENV


@pytest.fixture
def tracing_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_TRACING", "1")
    monkeypatch.setenv(HEARTH_NB_WHY_ENABLED_ENV, "1")
    from hearth_nb.app import load_settings

    return load_settings()


def _minimal_ctx(settings) -> TurnContext:
    provider = MagicMock()
    provider.aclose = AsyncMock()
    config = MagicMock()
    config.workspace_path = settings.data_dir / "nb"
    config.agents.defaults.model = "llama3.2"
    config.agents.defaults.context_window_tokens = 8192
    from nanobot.agent.tools.registry import ToolRegistry

    from hearth_nb.integrity_hook import TurnIntegrityState
    from hearth_nb.turn_policy import TurnRoute

    return TurnContext(
        user_text="hello",
        settings=settings,
        config=config,
        chat_id="hearth-nb",
        trace_channel="test",
        history=None,
        turn_route=TurnRoute(),
        provider=provider,
        registry=ToolRegistry(),
        approval_gate=None,
        state=TurnIntegrityState(user_text="hello"),
        prior_messages=None,
        channel_deliveries=None,
        system_prompt=None,
        model_user_text=None,
        doc_view=None,
        file_context=None,
        source_message_id=None,
        reply_target_text=None,
        user_id=None,
    )


def test_handler_order_pinned() -> None:
    assert HANDLER_ORDER == (
        "briefing_setup",
        "capabilities_help",
        "permission_check",
        "greeting",
        "nudges",
        "starter_routines",
        "routine_offers",
        "routine_manager",
        "quiet_hours",
        "scheduled_tasks",
        "event_triggers",
        "watch_early",
        "orders_early",
        "meal_early",
        "list_add_early",
        "list_read_early",
        "reminder_early",
        "mail_draft_early",
        "meeting_prep_early",
        "package_tracking_early",
        "spending_totals_early",
        "money_admin_early",
        "saved_articles_early",
        "meeting_notes_early",
        "page_save",
        "sheet_analysis_early",
        "pdf_toolkit_early",
        "image_toolkit_early",
        "data_export_early",
        "bills_ledger_early",
        "upkeep_log_early",
        "receipt_vault_early",
        "clipboard_early",
        "relationship_context_early",
        "newsletters_early",
        "mail_questions_early",
        "photo_save_early",
        "google_connect_early",
        "google_mail_early",
        "calendar_write_early",
        "calendar_read_early",
        "organize_files_early",
        "directions_early",
        "apple_reminders_early",
        "shortcuts_run_early",
        "recall_early",
        "notebook_early",
        "weather_early",
        "browser_table_csv",
        "research_early",
        "preference_setup",
        "everyday_early",
        "pdf_form_early",
        "spreadsheet_make_early",
        "spreadsheet_early",
        "send_early",
        "mail_write_refusal_early",
        "preference_early",
        "rewrite_setup",
        "skill_early",
        "agent_loop",
    )


async def _exercise_handler(
    handler_name: str, tracing_settings, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    setup_only = {"briefing_setup", "preference_setup", "rewrite_setup"}
    handler = next(h for h in registered_handlers() if h.name == handler_name)
    ctx = _minimal_ctx(tracing_settings)
    rt = trace_db.get_tracing(tracing_settings)
    assert rt is not None

    if handler_name == "capabilities_help":
        ctx.user_text = "help"
    if handler_name == "permission_check":
        monkeypatch.setenv("HEARTH_NB_PERMISSION_CHECK_ENABLED", "1")
        from hearth_nb.permission_check.probe import FakePermissionProbeBackend, set_permission_probe_backend_for_tests

        set_permission_probe_backend_for_tests(FakePermissionProbeBackend({"calendars": "granted"}))
        ctx.user_text = "check permissions"
    if handler_name == "greeting":
        ctx.user_text = "Hello"
    if handler_name == "recall_early":
        monkeypatch.setenv("HEARTH_NB_RECALL_ACROSS_SOURCES_ENABLED", "1")
        ctx.user_text = "Recall the kitchen remodel"
    if handler_name == "nudges":
        monkeypatch.setenv("HEARTH_NB_NUDGES_ENABLED", "1")
        monkeypatch.setattr("hearth_nb.memory.bootstrap._is_chat_text", lambda text: True)
        ctx.user_text, ctx.trace_channel = "Stop nudging me", "hearth-nb"
    if handler_name == "starter_routines":
        monkeypatch.setenv("HEARTH_NB_STARTER_ROUTINES_ENABLED", "1")
        monkeypatch.setattr("hearth_nb.memory.bootstrap._is_chat_text", lambda text: True)
        ctx.user_text, ctx.trace_channel = "Suggest some routines", "hearth-nb"
    if handler_name == "routine_offers":
        monkeypatch.setenv("HEARTH_NB_ROUTINE_OFFERS_ENABLED", "1")
        monkeypatch.setattr("hearth_nb.memory.bootstrap._is_chat_text", lambda text: True)
        ctx.user_text, ctx.trace_channel = "Don't suggest routines", "hearth-nb"
    if handler_name == "routine_manager":
        monkeypatch.setenv("HEARTH_NB_ROUTINE_MANAGER_ENABLED", "1")
        ctx.user_text = "What are you watching for me?"
    if handler_name == "event_triggers":
        async def structured(*args, model_cls, **kwargs):
            return model_cls(kind="mail", sender="", topic="", minutes=0, folder="")

        monkeypatch.setenv("HEARTH_NB_EVENT_TRIGGERS_ENABLED", "1")
        monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "false")
        monkeypatch.setattr("hearth_nb.research_ollama.ollama_json_chat", structured)
        ctx.user_text = "Let me know when I get new mail"
    if handler_name == "quiet_hours":
        monkeypatch.setenv("HEARTH_NB_QUIET_HOURS_ENABLED", "1")
        ctx.user_text = "What are my quiet hours?"
    if handler_name == "scheduled_tasks":
        monkeypatch.setenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED", "true")
        ctx.user_text = "what do I have scheduled?"
    if handler_name == "package_tracking_early":
        monkeypatch.setenv("HEARTH_NB_PACKAGE_TRACKING_ENABLED", "1")
        monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "true")

        async def _package_reply(*_a, **_k):
            return "In transit to you."

        monkeypatch.setattr("hearth_nb.package_tracking.handle_package_turn", _package_reply)
        ctx.user_text = "where's my package? 1Z999AA10123456784"
    if handler_name == "spending_totals_early":
        monkeypatch.setenv("HEARTH_NB_SPENDING_TOTALS_ENABLED", "1")

        async def _spending_reply(*_a, **_k):
            return "Spending on Amazon for calendar year 2026: $10.00 across 1 receipt(s)."

        monkeypatch.setattr("hearth_nb.spending_totals.handle_spending_totals_turn", _spending_reply)
        ctx.user_text = "What did I spend on Amazon this year?"
    if handler_name == "organize_files_early":
        monkeypatch.setenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", "1")
        monkeypatch.setattr(
            "hearth_nb.organize_turn.handle_organize_turn",
            lambda *_a, **_k: "Organize 1 item(s)",
        )
        ctx.user_text = "move all PDFs into Taxes 2026"
    if handler_name == "directions_early":
        monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
        monkeypatch.setattr(
            "hearth_nb.directions.turn.handle_directions_turn",
            lambda *_a, **_k: ("About 28 minutes to SFO. Open in Maps: https://maps.apple.com/", "travel_time"),
        )
        ctx.user_text = "how long to drive to SFO?"
    if handler_name == "money_admin_early":
        monkeypatch.setenv("HEARTH_NB_MONEY_ADMIN_ENABLED", "1")

        async def _money_reply(*_a, **_k):
            return "Recurring subscriptions I found in Mail (read-only):\n- Example — $1.00/month"

        monkeypatch.setattr("hearth_nb.money_admin.handle_money_admin_turn", _money_reply)
        ctx.user_text = "Find every subscription I'm paying for"
    if handler_name == "mail_draft_early":
        monkeypatch.setenv("HEARTH_NB_MAIL_DRAFT_ENABLED", "1")
        monkeypatch.setattr(
            "hearth_nb.mail.drafts.handle_draft_turn",
            lambda *_a, **_k: "Saved a draft (has not been sent).",
        )
        ctx.user_text = "reply to Sam saying hi"
    if handler_name == "meeting_prep_early":
        monkeypatch.setenv("HEARTH_NB_MEETING_PREP_ENABLED", "1")
        monkeypatch.setattr(
            "hearth_nb.meeting_prep.handle_meeting_prep_turn",
            lambda *_a, **_k: "Meeting prep: 'Standup' — 2:00 PM (source: calendar)",
        )
        ctx.user_text = "Prep me for my 2 PM"
    if handler_name == "send_early":
        monkeypatch.setattr(
            "hearth_nb.turn.handlers.send.apply_send_turn_before_agent",
            AsyncMock(return_value=SimpleNamespace(early_reply="Draft prepared.")),
        )
    if handler_name == "mail_write_refusal_early":
        monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
        ctx.user_text = "delete my latest email"
    handler_module = type(handler).__module__
    fixture_reply = "Fixture reply from the local adapter."
    if handler_name == "orders_early":
        monkeypatch.setenv("HEARTH_NB_ORDERS_RETURNS_ENABLED", "1")
        ctx.user_text = "Show my order history"
        monkeypatch.setattr("hearth_nb.mail.orders.handle_order_request", lambda *_a, **_kw: fixture_reply)
    if handler_name == "watch_early":
        monkeypatch.setenv("HEARTH_NB_WATCH_PAGE_ENABLED", "1")
        ctx.user_text = "List my watches"
        monkeypatch.setattr(f"{handler_module}.try_watch_turn_reply", AsyncMock(return_value=fixture_reply))
    if handler_name == "meal_early":
        ctx.handler_notes["meal_request"] = SimpleNamespace(urls=[])
        monkeypatch.setattr(f"{handler_module}.run_meal_turn", AsyncMock(return_value=fixture_reply))
    if handler_name in {"list_add_early", "list_read_early"}:
        monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "1")
        ctx.user_text = (
            "Add milk to my grocery list" if handler_name == "list_add_early"
            else "What's on my grocery list?"
        )
    if handler_name == "reminder_early":
        monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
        ctx.user_text = "List my reminders"
        service = SimpleNamespace(store=SimpleNamespace(list_for_chat=lambda _chat: []))
        monkeypatch.setattr("hearth_nb.reminders.runtime.get_reminder_service", lambda _settings: service)
    if handler_name == "google_connect_early":
        monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "1")
        ctx.user_text = "Connect my Gmail"
        monkeypatch.setattr(f"{handler_module}.handle_google_connect_turn", lambda _text: fixture_reply)
    if handler_name == "google_mail_early":
        monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "1")
        ctx.user_text = "Summarize my inbox"
        monkeypatch.setattr(f"{handler_module}.handle_google_mail_turn", lambda _text: fixture_reply)
    if handler_name == "calendar_write_early":
        from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
        from hearth_nb.calendar_write import (
            FakeCalendarWriteBackend,
            reset_calendar_write_backend_for_tests,
            set_calendar_write_backend_for_tests,
        )
        from hearth_nb.intent_router import route_from_intent
        from hearth_nb.tools.calendar_write import CreateEventTool
        from hearth_nb.tools.gated import ApprovalGatedTool

        monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "1")
        ctx.user_text = "Book haircut Saturday 11am"
        ctx.turn_route = route_from_intent(ctx.user_text)
        backend = FakeCalendarWriteBackend()
        set_calendar_write_backend_for_tests(backend)
        request.addfinalizer(reset_calendar_write_backend_for_tests)
        ctx.registry.register(
            ApprovalGatedTool(
                CreateEventTool(),
                gate=ApprovalGate(PendingApprovalStore(tracing_settings.data_dir / "ap.db")),
                chat_id=ctx.chat_id,
                impact=ImpactTag.OUTBOUND,
            )
        )
    if handler_name == "page_save":
        monkeypatch.setenv("HEARTH_NB_PAGE_SAVE_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.page_save.handle_turn", AsyncMock(return_value=fixture_reply))
        ctx.user_text, ctx.user_id = "Add this to my calendar:\nSample Seed Fair\nMay 5, 2030 at 6 pm, Sample Library", "test-user"
    if handler_name == "saved_articles_early":
        monkeypatch.setenv("HEARTH_NB_SAVED_ARTICLES_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.saved_articles.handle_turn", AsyncMock(return_value=fixture_reply))
        ctx.user_text, ctx.user_id = "Save https://example.com/post for later", "test-user"
    if handler_name == "meeting_notes_early":
        monkeypatch.setenv("HEARTH_NB_MEETING_NOTES_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.meeting_notes.handle_turn", AsyncMock(return_value=fixture_reply))
        ctx.user_text, ctx.user_id = "Clean up these meeting notes:\nWe agreed to paint the hall blue\nSam will buy the paint by Friday", "test-user"
    if handler_name == "sheet_analysis_early":
        monkeypatch.setenv("HEARTH_NB_SHEET_ANALYSIS_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.sheet_analysis.handle_turn", AsyncMock(return_value=fixture_reply))
        ctx.user_text, ctx.user_id = "Total Amount in spending.csv", "test-user"
        ctx.settings = replace(ctx.settings, document_qa_enabled=True)
    if handler_name == "pdf_toolkit_early":
        monkeypatch.setenv("HEARTH_NB_PDF_TOOLKIT_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.pdf_toolkit.handle_turn", AsyncMock(return_value=fixture_reply))
        ctx.user_text, ctx.user_id = "Merge lease.pdf and rules.pdf", "test-user"
    if handler_name == "image_toolkit_early":
        monkeypatch.setenv("HEARTH_NB_IMAGE_TOOLKIT_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.image_toolkit.handle_turn", AsyncMock(return_value=fixture_reply))
        ctx.user_text, ctx.user_id = "Strip the location from beach.jpg", "test-user"
    if handler_name == "data_export_early":
        monkeypatch.setenv("HEARTH_NB_DATA_EXPORT_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.data_export.handle_turn", AsyncMock(return_value=fixture_reply))
        ctx.user_text, ctx.user_id = "Export all my Hearth data", "test-user"
    if handler_name == "bills_ledger_early":
        monkeypatch.setenv("HEARTH_NB_BILLS_LEDGER_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.bills_ledger.handle_turn", lambda _ctx: fixture_reply)
        ctx.user_text, ctx.user_id = "Show my subscriptions", "test-user"
    if handler_name == "upkeep_log_early":
        monkeypatch.setenv("HEARTH_NB_UPKEEP_LOG_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.upkeep_log.handle_turn", AsyncMock(return_value=fixture_reply))
        ctx.user_text, ctx.user_id = "Show my maintenance log", "test-user"
    if handler_name == "receipt_vault_early":
        monkeypatch.setenv("HEARTH_NB_RECEIPT_VAULT_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.receipt_vault.handle_turn", AsyncMock(return_value=fixture_reply))
        ctx.user_text, ctx.user_id = "Show my receipts", "test-user"
    if handler_name == "clipboard_early":
        monkeypatch.setenv("HEARTH_NB_CLIPBOARD_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.clipboard.handle_turn", AsyncMock(return_value=fixture_reply))
        ctx.user_text, ctx.user_id = "Summarize what I just copied", "test-user"
    if handler_name == "relationship_context_early":
        monkeypatch.setenv("HEARTH_NB_RELATIONSHIP_CONTEXT_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.relationship_context.handle_turn", AsyncMock(return_value=fixture_reply))
        ctx.user_text, ctx.user_id = "When did I last talk to Maya?", "test-user"
    if handler_name == "newsletters_early":
        monkeypatch.setenv("HEARTH_NB_NEWSLETTER_DIGEST_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.newsletters.handle_turn", AsyncMock(return_value=fixture_reply))
        ctx.user_text, ctx.user_id = "Summarize my newsletters this week", "test-user"
    if handler_name == "mail_questions_early":
        monkeypatch.setattr(f"{handler_module}.questions.handle_turn", AsyncMock(return_value=fixture_reply))
        ctx.user_text, ctx.user_id = "Did the bank email me?", "test-user"
    if handler_name == "photo_save_early":
        from hearth_nb.photos.save import FLAG

        for flag in (FLAG, "HEARTH_NB_PHOTOS_ENABLED", "HEARTH_NB_PHOTO_OCR_PERSIST"):
            monkeypatch.setenv(flag, "1")
        ctx.user_text, ctx.user_id = "Save this to Notes", "test-user"
    if handler_name == "calendar_read_early":
        monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "1")
        ctx.user_text = "What's on my calendar today?"
        monkeypatch.setattr(f"{handler_module}.list_events_for_query", lambda _query: [])
        monkeypatch.setattr(f"{handler_module}.format_calendar_reply", lambda _query, _events: fixture_reply)
    if handler_name == "apple_reminders_early":
        monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
        ctx.user_text = "Remind me tomorrow at 9 am to water the plants"
        monkeypatch.setattr(f"{handler_module}.handle_apple_reminder_turn", lambda *_a, **_kw: fixture_reply)
    if handler_name == "shortcuts_run_early":
        monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "1")
        ctx.user_text = "Run the Hearth Test shortcut"
        monkeypatch.setattr("hearth_nb.shortcuts.turn.handle_shortcut_run_turn", lambda *_a, **_kw: fixture_reply)
    if handler_name == "notebook_early":
        ctx.user_text = "List notes"
        monkeypatch.setattr(f"{handler_module}.try_notebook_early_reply", lambda *_a, **_kw: fixture_reply)
    if handler_name == "browser_table_csv":
        monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
        monkeypatch.delenv("HEARTH_NB_BROWSER_TABLE_CSV_ENABLED", raising=False)
        ctx.user_text = "Use the browser to show the table at https://example.com/ as CSV"
    if handler_name in {"weather_early", "research_early"}:
        monkeypatch.setenv("HEARTH_NB_RESEARCH_ENABLED", "1")
        ctx.user_text = "Research the history of the Golden Gate Bridge" if handler_name == "research_early" else "What's the weather?"
        func = "apply_research_turn_early_reply" if handler_name == "research_early" else "apply_weather_time_early_reply"
        monkeypatch.setattr(f"{handler_module}.{func}", AsyncMock(return_value=SimpleNamespace(reply=fixture_reply)))
    if handler_name in {"everyday_early", "spreadsheet_early", "spreadsheet_make_early", "pdf_form_early"}:
        helper = {
            "pdf_form_early": "try_fill_pdf_form_turn",
            "everyday_early": "apply_everyday_turn_before_agent",
            "spreadsheet_early": "apply_spreadsheet_turn_before_agent",
            "spreadsheet_make_early": "try_make_spreadsheet_turn",
        }[handler_name]
        stub = (
            AsyncMock(return_value=fixture_reply)
            if handler_name in {"spreadsheet_make_early", "pdf_form_early"}
            else lambda *_a, **_kw: SimpleNamespace(early_reply=fixture_reply)
        )
        monkeypatch.setattr(f"{handler_module}.{helper}", stub)
    if handler_name == "preference_early":
        from hearth_nb.action_verify import ToolResultRecord

        ctx.pref_setup = SimpleNamespace(early_reply=fixture_reply, store=None)
        ctx.state.tool_results.append(ToolResultRecord("save_preference", "ok", "ok"))
    if handler_name == "skill_early":
        monkeypatch.setenv("HEARTH_NB_SKILLS_ENABLED", "1")
        monkeypatch.setattr(f"{handler_module}.apply_skill_turn_before_agent", AsyncMock(return_value=SimpleNamespace(early_reply=fixture_reply)))
    if handler_name == "briefing_setup":
        assert handler.match(ctx) in {True, False}
        outcome = await handler.handle(ctx)
        assert outcome is None
        return
    if handler_name in setup_only:
        with trace_db.turn_trace(
            tracing_settings,
            source="hearth-nb",
            channel="test",
            chat_id=ctx.chat_id,
            user_message=ctx.user_text,
        ) as traced:
            ctx.traced = traced
            from hearth_nb.integrity_hook import HearthIntegrityHook
            from hearth_nb.tracing_hook import TracingHook

            ctx.tracing_hook = TracingHook(
                traced,
                model_name="llama3.2",
                num_ctx=4096,
                registry=ctx.registry,
            )
            ctx.handler_notes["integrity_hook"] = HearthIntegrityHook(ctx.registry, ctx.state)
            outcome = await handler.handle(ctx)
        assert outcome is None
        return

    with trace_db.turn_trace(
        tracing_settings,
        source="hearth-nb",
        channel="test",
        chat_id=ctx.chat_id,
        user_message=ctx.user_text,
    ) as traced:
        ctx.traced = traced
        from hearth_nb.integrity_hook import HearthIntegrityHook
        from hearth_nb.tracing_hook import TracingHook

        ctx.tracing_hook = TracingHook(
            traced,
            model_name="llama3.2",
            num_ctx=4096,
            registry=ctx.registry,
        )
        ctx.handler_notes["integrity_hook"] = HearthIntegrityHook(ctx.registry, ctx.state)

        assert handler.match(ctx), handler_name
        outcome = await handler.handle(ctx)
        assert outcome is not None, handler_name

        await complete_handler_path(ctx, outcome, handler_name=handler_name)

    turn = rt.store.recent_turns(1)[0]
    quotes_mail = handler_name in {"newsletters_early", "relationship_context_early"}  # kept out of the trace (HEA-625)
    assert bool((turn.get("final_reply") or "").strip()) is not quotes_mail
    if handler_name == "calendar_write_early":
        assert "'haircut'" in turn["final_reply"]
        assert "yes" in turn["final_reply"].lower()
        assert ctx.state.tool_results[0].status == "approval_required"
        assert not backend.events
    full = rt.store.full_trace(turn["trace_id"])
    assert full is not None
    events = rt.store.events_for(turn["trace_id"])
    assert events is not None
    handler_events = [ev for ev in events if ev.get("name") == "why_handler"]
    if outcome.redact_send_history:
        assert not handler_events
    else:
        assert [ev["attrs"] for ev in handler_events] == [{"handler": handler_name}]
    if handler_name == "preference_early":
        assert any(ev.get("name") == "why_tool" for ev in events)
    elif handler_name in {
        "mail_draft_early",
        "send_early",
        "mail_write_refusal_early",
        "meeting_prep_early",
        "package_tracking_early",
        "spending_totals_early",
        "money_admin_early",
        "google_connect_early",
        "google_mail_early",
        "calendar_read_early",
        "organize_files_early",
        "directions_early",
        "notebook_early",
        "weather_early",
        "everyday_early",
        "spreadsheet_early",
        "skill_early",
    }:
        assert not any(
            ev.get("name") in {"why_tool", "why_source", "why_memory"} for ev in events
        )


@pytest.mark.parametrize("handler_name", [n for n in HANDLER_ORDER if n != "agent_loop"])
def test_handler_finalize_writes_trace_and_why(
    handler_name: str,
    tracing_settings,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    asyncio.run(_exercise_handler(handler_name, tracing_settings, monkeypatch, request))


def test_help_message_with_url_does_not_prefetch(
    tracing_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Help shortcut runs before fetch bind/prefetch (HEA-241 / Codex)."""
    from hearth_nb.turn.pipeline import run_handler_pipeline

    prefetch_calls = 0
    bind_calls = 0

    async def _no_prefetch(*args, **kwargs):
        nonlocal prefetch_calls
        prefetch_calls += 1
        return None

    def _no_bind(*args, **kwargs):
        nonlocal bind_calls
        bind_calls += 1
        return object()

    monkeypatch.setattr("hearth_nb.url_prefetch.url_prefetch_user_message", _no_prefetch)
    monkeypatch.setattr("hearth_nb.turn.trace_scope.bind_fetch_turn_context", _no_bind)
    monkeypatch.setenv("HEARTH_NB_URL_PREFETCH_ENABLED", "1")

    ctx = _minimal_ctx(tracing_settings)
    ctx.user_text = "help https://example.com/page"
    monkeypatch.setattr(
        "hearth_nb.turn.handlers.help.user_message_requests_capabilities_help",
        lambda t: t.strip().lower().startswith("help"),
    )
    monkeypatch.setattr(
        "hearth_nb.turn.handlers.help.capabilities_help_turn_reply",
        lambda t: "I can remember things." if t.strip().lower().startswith("help") else None,
    )

    reply = asyncio.run(run_handler_pipeline(ctx))
    assert "remember" in reply.lower()
    assert prefetch_calls == 0
    assert bind_calls == 0
    from hearth_nb.why_command import format_why_reply

    rt = trace_db.get_tracing(tracing_settings)
    assert rt is not None
    turn = rt.store.recent_turns(1)[0]
    assert "Reply handler: capabilities_help" in format_why_reply(
        rt.store.full_trace(turn["trace_id"]) or {}
    )


def test_briefing_context_not_leaked_when_undo_shortcut_wins(
    tracing_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Briefing is set only after undo on main; undo must not inherit prepare-time briefing."""
    from hearth_nb.briefing import runtime as briefing_runtime

    briefing_sets = 0
    real_set = briefing_runtime.set_briefing_turn_context

    def _track_set(ctx):
        nonlocal briefing_sets
        briefing_sets += 1
        return real_set(ctx)

    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BRIEFING_ENABLED", "1")
    monkeypatch.setattr(briefing_runtime, "set_briefing_turn_context", _track_set)
    from hearth_nb.turn import prepare as prepare_mod

    monkeypatch.setattr(
        "hearth_nb.undo_turn.try_undo_turn_reply",
        lambda *a, **k: "Restored preference.",
    )
    provider = MagicMock()
    provider.aclose = AsyncMock()
    kwargs = _minimal_prepare_kwargs(tracing_settings, provider)
    asyncio.run(prepare_mod.prepare_turn_context("undo", **kwargs))
    assert briefing_sets == 0
    assert briefing_runtime.get_briefing_turn_context() is None


def test_undo_shortcut_calls_try_undo_once_and_finalizes(
    tracing_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def _spy_undo(*args, **kwargs):
        nonlocal calls
        calls += 1
        return "Undone."

    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.setattr("hearth_nb.action_journal.undo_enabled", lambda: True)
    monkeypatch.setattr("hearth_nb.undo_turn.try_undo_turn_reply", _spy_undo)
    from hearth_nb.turn.undo_shortcut import complete_undo_immediate_reply

    out = complete_undo_immediate_reply(
        "undo",
        settings=tracing_settings,
        history=None,
        chat_id="undo-once",
        source_message_id=None,
    )
    assert calls == 1
    assert out is not None
    assert "undone" in out.lower()


def test_notebook_match_handle_calls_hook_once(
    tracing_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def _spy(*args, **kwargs):
        nonlocal calls
        calls += 1
        return "notebook ok"

    monkeypatch.setattr("hearth_nb.turn.handlers.notebook.try_notebook_early_reply", _spy)
    from hearth_nb.turn.handlers.notebook import NotebookHandler

    ctx = _minimal_ctx(tracing_settings)
    ctx.user_text = "list notes"
    handler = NotebookHandler()
    assert handler.match(ctx) is True
    asyncio.run(handler.handle(ctx))
    assert calls == 1


def _minimal_prepare_kwargs(settings, provider):
    from nanobot.agent.tools.registry import ToolRegistry
    from hearth_nb.integrity_hook import TurnIntegrityState

    config = MagicMock()
    config.workspace_path = settings.data_dir / "nb"
    return {
        "settings": settings,
        "config": config,
        "system_prompt": None,
        "registry": None,
        "tool_pool": None,
        "approval_gate": None,
        "chat_id": "undo-prep",
        "prior_messages": None,
        "integrity_state": TurnIntegrityState(user_text="undo"),
        "channel_deliveries": None,
        "trace_channel": "test",
        "model_user_text": None,
        "inbound_document_view": None,
        "uploaded_file_context": None,
        "turn_route": None,
        "source_message_id": None,
        "reply_target_text": None,
        "user_id": None,
        "provider": provider,
    }


def test_prepare_undo_skips_registry_skill_and_approval_gate(
    tracing_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.turn import prepare as prepare_mod

    pool_calls = 0
    skill_reg_calls = 0
    gate_calls = 0

    def _pool(*args, **kwargs):
        nonlocal pool_calls
        pool_calls += 1
        return []

    def _skill_reg(*args, **kwargs):
        nonlocal skill_reg_calls
        skill_reg_calls += 1

    def _gate(*args, **kwargs):
        nonlocal gate_calls
        gate_calls += 1
        return MagicMock()

    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "0")
    monkeypatch.delenv("HEARTH_NB_SKILLS_ENABLED", raising=False)
    monkeypatch.setattr("hearth_nb.undo_turn.try_undo_turn_reply", lambda *a, **k: "undone")
    monkeypatch.setattr("hearth_nb.app.build_hearth_tool_pool", _pool)
    monkeypatch.setattr(
        "hearth_nb.skills.loader.register_skill_enable_executor", _skill_reg
    )
    monkeypatch.setattr(
        "hearth_nb.channels.telegram_approvals.approval_gate_for", _gate
    )

    provider = MagicMock()
    provider.aclose = AsyncMock()
    kwargs = _minimal_prepare_kwargs(tracing_settings, provider)
    _, approval, _redact, undo_imm = asyncio.run(
        prepare_mod.prepare_turn_context("undo", **kwargs)
    )
    assert undo_imm is not None
    assert approval is None
    assert pool_calls == 0
    assert skill_reg_calls == 0
    assert gate_calls == 0


def test_agent_loop_cleanup_closes_provider_when_browser_raises(
    tracing_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.briefing.runtime import (
        BriefingTurnContext,
        get_briefing_turn_context,
        nb_briefing_enabled,
        set_briefing_turn_context,
    )
    from hearth_nb.fetch_relevance import bind_fetch_turn_context
    from hearth_nb.turn.completion import cleanup_agent_loop_turn

    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BRIEFING_ENABLED", "1")
    assert nb_briefing_enabled()

    async def _exercise() -> None:
        order: list[str] = []

        async def _browser_close():
            order.append("browser")
            raise RuntimeError("browser shutdown failed")

        async def _aclose():
            order.append("provider")

        ctx = _minimal_ctx(tracing_settings)
        ctx.provider.aclose = _aclose
        ctx.fetch_ctx = bind_fetch_turn_context(user_query="q", num_ctx=4096)
        set_briefing_turn_context(BriefingTurnContext(chat_id="c", user_turn_text="q"))

        monkeypatch.setattr(
            "hearth_nb.browser.runtime.close_browser_turn_session", _browser_close
        )

        with pytest.raises(RuntimeError, match="browser shutdown failed"):
            await cleanup_agent_loop_turn(ctx)

        assert order.index("browser") < order.index("provider")
        assert ctx.fetch_ctx is None
        assert get_briefing_turn_context() is None

    asyncio.run(_exercise())

@pytest.mark.parametrize(("enabled", "redacted"), [(False, False), (True, True)])
def test_why_handler_event_preserves_privacy_and_feature_flag(
    tracing_settings, monkeypatch: pytest.MonkeyPatch, enabled: bool, redacted: bool
) -> None:
    from hearth_nb.turn.protocol import HandlerResult
    from hearth_nb.turn.trace_scope import trace_chat_turn

    monkeypatch.setenv(HEARTH_NB_WHY_ENABLED_ENV, "1" if enabled else "0")
    ctx = _minimal_ctx(tracing_settings)
    with trace_chat_turn(ctx):
        asyncio.run(
            complete_handler_path(
                ctx,
                HandlerResult(reply="Completed.", redact_send_history=redacted),
                handler_name="send_early" if redacted else "greeting",
            )
        )
    rt = trace_db.get_tracing(tracing_settings)
    assert rt is not None
    turn = rt.store.recent_turns(1)[0]
    assert not any(
        ev.get("name") == "why_handler" for ev in rt.store.events_for(turn["trace_id"]) or []
    )


@pytest.mark.parametrize(
    "handler_name",
    [
        name
        for name in HANDLER_ORDER
        if name not in {"briefing_setup", "preference_setup", "rewrite_setup", "agent_loop"}
    ],
)
def test_registered_reply_routes_through_actual_pipeline(
    handler_name: str, tracing_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise pipeline dispatch/finalization without calling handler integrations."""
    from hearth_nb.turn.pipeline import run_handler_pipeline
    from hearth_nb.turn.protocol import HandlerResult
    from hearth_nb.why_command import format_why_reply

    target = next(handler for handler in registered_handlers() if handler.name == handler_name)
    for handler in registered_handlers():
        monkeypatch.setattr(
            type(handler), "match", lambda self, _ctx: self.name == handler_name
        )
    handle = AsyncMock(return_value=HandlerResult(reply="Fixture reply."))
    monkeypatch.setattr(type(target), "handle", handle)
    monkeypatch.setattr("hearth_nb.turn.pipeline.prefetch_urls_for_turn", AsyncMock())
    monkeypatch.setattr("hearth_nb.turn.pipeline.bind_trace_hooks", AsyncMock())

    assert asyncio.run(run_handler_pipeline(_minimal_ctx(tracing_settings))) == "Fixture reply."
    handle.assert_awaited_once()
    rt = trace_db.get_tracing(tracing_settings)
    assert rt is not None
    turn = rt.store.recent_turns(1)[0]
    assert turn.get("final_reply") == "Fixture reply."
    trace = rt.store.full_trace(turn["trace_id"]) or {}
    assert f"Reply handler: {handler_name}" in format_why_reply(trace)
