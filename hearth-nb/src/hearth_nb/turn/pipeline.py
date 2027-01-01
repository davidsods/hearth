"""Run the ordered handler pipeline inside a single turn trace."""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from nanobot.agent.hook import AgentHook
from nanobot.agent.runner import AgentRunSpec
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import ToolCallRequest
from nanobot.utils.llm_runtime import LLMRuntime

from hearth_nb.integrity_hook import TurnIntegrityState, classify_tool_result
from hearth_nb.provider_request_log import suppress_provider_request_dump
from hearth_nb.read_check import _ROW, _SEARCH_FOR, LiveReadRunner, _mail_list
from hearth_nb.reply_prompt_guard import block_system_prompt_leak_reply
from hearth_nb.secret_redaction import redact_reply
from hearth_nb import meeting_notes, page_save, routine_offers, saved_articles, sheet_analysis, starter_routines
from hearth_nb.browser.takeover import bind_takeover_turn, reset_takeover_turn
from hearth_nb.memory_learn import remember_offer
from hearth_nb.memory import bootstrap
from hearth_nb.memory.knowledge_crawl import contacts_memory_access
from hearth_nb.reminders.runtime import get_reminder_turn_context
from hearth_nb.runtime_control import track_turn
from hearth_nb.tools.mac_app_control import frontmost_app_reply, is_mac_app_inspection
from hearth_nb.turn.completion import (
    complete_approval_pending_path,
    complete_handler_path,
    teardown_turn,
)
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.registry import registered_handlers
from hearth_nb.turn.trace_scope import bind_trace_hooks, prefetch_urls_for_turn, trace_chat_turn
from hearth_nb.turn_trace import start_turn, update_turn

_PRE_TRACE_HANDLER_NAMES = frozenset({"briefing_setup"})
_BEFORE_FETCH_HANDLER_NAMES = frozenset(
    {
        "capabilities_help",
        "permission_check",
        "greeting",
        "nudges",
        "starter_routines",
        "routine_offers",
        "routine_manager",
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
        "saved_articles_early",
        "meeting_notes_early",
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
        "package_tracking_early",
        "spending_totals_early",
        "money_admin_early",
        "google_connect_early",
        "google_mail_early",
        "calendar_read_early",
        "organize_files_early",
    }
)


def _skipped_in_scheduled_run(handler) -> bool:
    """A scheduled run (HEA-336) may only use the agent loop, never early direct-write handlers."""
    from hearth_nb.scheduled_tasks.guard import scheduled_run_active

    return scheduled_run_active() and handler.name != "agent_loop"


async def _run_matched_handler(ctx: TurnContext, handler) -> str | None:
    if _skipped_in_scheduled_run(handler) or not handler.match(ctx):
        return None
    outcome = await handler.handle(ctx)
    if outcome is None:
        return None
    if outcome.skip_turn_completion:
        return outcome.reply
    return await complete_handler_path(ctx, outcome, handler_name=handler.name)


async def run_handler_pipeline(ctx: TurnContext) -> str:
    handlers = registered_handlers()
    by_name = {h.name: h for h in handlers}

    briefing = by_name["briefing_setup"]
    goal_save_tool = ctx.handler_notes.get("goal_save_tool")
    if goal_save_tool is None and "browser_resume_url" not in ctx.handler_notes and briefing.match(ctx):
        await briefing.handle(ctx)

    start_turn()
    intent = ctx.turn_route.turn_intent
    update_turn(
        tool_profile=ctx.turn_route.tool_profile,
        turn_intent=intent.value if intent is not None else None,
    )
    with trace_chat_turn(ctx):
        if goal_save_tool is not None or "browser_resume_url" in ctx.handler_notes:
            await bind_trace_hooks(ctx)
            reply = await _run_matched_handler(ctx, by_name["agent_loop"])
            assert reply is not None
            return reply

        file_read = ctx.handler_notes.get("file_read_turn")
        searched = getattr(file_read, "searched", False)
        if file_read is not None and getattr(file_read, "reply", None) is not None:
            from hearth_nb.turn.protocol import HandlerResult

            if searched:
                update_turn(tools_invoked=["search_local_files"])
                from hearth_nb import tracing

                tracing.update_turn(tools_invoked=["search_local_files"])

            return await complete_handler_path(
                ctx,
                HandlerResult(
                    reply=file_read.reply,
                    reset_briefing=True,
                    remember_history_plain=True,
                ),
                handler_name="file_read",
            )

        help_handler = by_name["capabilities_help"]
        early = await _run_matched_handler(ctx, help_handler)
        if early is not None:
            return early

        permission_handler = by_name["permission_check"]
        early = await _run_matched_handler(ctx, permission_handler)
        if early is not None:
            return early

        greeting_handler = by_name["greeting"]
        early = await _run_matched_handler(ctx, greeting_handler)
        if early is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["nudges"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["starter_routines"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["routine_offers"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["routine_manager"])) is not None:
            return early

        watch_handler = by_name["watch_early"]
        early = await _run_matched_handler(ctx, watch_handler)
        if early is not None:
            return early

        await bind_trace_hooks(ctx)
        if searched:
            ctx.tracing_hook.record_deterministic_tool("search_local_files", status="ok")

        # First, because the request is about the copied text, whatever else it names: "save the receipt I just copied to Notes".
        if (early := await _run_matched_handler(ctx, by_name["clipboard_early"])) is not None:
            return early

        # Before the file, picture and page handlers: "save the receipt monitor.pdf" names a file but isn't for them.
        if (early := await _run_matched_handler(ctx, by_name["receipt_vault_early"])) is not None:
            return early

        # Before the link in the message is read, because this handler reads it itself.
        if (early := await _run_matched_handler(ctx, by_name["saved_articles_early"])) is not None:
            return early

        # Before page_save, which also reads pasted text and "save it to Notes".
        if (early := await _run_matched_handler(ctx, by_name["meeting_notes_early"])) is not None:
            return early

        # A link in this message is read further down, and the handler runs again in the loop after it.
        if (early := await _run_matched_handler(ctx, by_name["page_save"])) is not None:
            return early

        # A question that names a spreadsheet is about that file, not about lists, orders or spending mail.
        if (early := await _run_matched_handler(ctx, by_name["sheet_analysis_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["pdf_toolkit_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["image_toolkit_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["data_export_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["bills_ledger_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["upkeep_log_early"])) is not None:
            return early

        # Before orders, meals and the calendar: "when am I next meeting Maya?" is about a person, not a day.
        if (early := await _run_matched_handler(ctx, by_name["relationship_context_early"])) is not None:
            return early

        # Before the general inbox summary and spending mail.
        if (early := await _run_matched_handler(ctx, by_name["newsletters_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["mail_questions_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["quiet_hours"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["scheduled_tasks"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["event_triggers"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["orders_early"])) is not None:
            return early

        meal_handler = by_name["meal_early"]
        early = await _run_matched_handler(ctx, meal_handler)
        if early is not None:
            return early

        list_add_handler = by_name["list_add_early"]
        early = await _run_matched_handler(ctx, list_add_handler)
        if early is not None:
            return early

        list_read_handler = by_name["list_read_early"]
        early = await _run_matched_handler(ctx, list_read_handler)
        if early is not None:
            return early

        reminder_handler = by_name["reminder_early"]
        early = await _run_matched_handler(ctx, reminder_handler)
        if early is not None:
            return early

        mail_handler = by_name["mail_draft_early"]
        early = await _run_matched_handler(ctx, mail_handler)
        if early is not None:
            return early

        package_handler = by_name["package_tracking_early"]
        early = await _run_matched_handler(ctx, package_handler)
        if early is not None:
            return early

        spending_handler = by_name["spending_totals_early"]
        early = await _run_matched_handler(ctx, spending_handler)
        if early is not None:
            return early

        money_admin_handler = by_name["money_admin_early"]
        early = await _run_matched_handler(ctx, money_admin_handler)
        if early is not None:
            return early

        google_connect_handler = by_name["google_connect_early"]
        early = await _run_matched_handler(ctx, google_connect_handler)
        if early is not None:
            return early

        google_mail_handler = by_name["google_mail_early"]
        early = await _run_matched_handler(ctx, google_mail_handler)
        if early is not None:
            return early

        calendar_read_handler = by_name["calendar_read_early"]
        early = await _run_matched_handler(ctx, calendar_read_handler)
        if early is not None:
            return early

        organize_handler = by_name["organize_files_early"]
        early = await _run_matched_handler(ctx, organize_handler)
        if early is not None:
            return early

        await prefetch_urls_for_turn(ctx)

        for handler in handlers:
            if handler.name in _PRE_TRACE_HANDLER_NAMES | _BEFORE_FETCH_HANDLER_NAMES:
                continue
            if _skipped_in_scheduled_run(handler) or not handler.match(ctx):
                continue
            outcome = await handler.handle(ctx)
            if outcome is None:
                continue
            if outcome.skip_turn_completion:
                return outcome.reply
            return await complete_handler_path(ctx, outcome, handler_name=handler.name)
    return ""


async def run_chat_handler_pipeline(
    ctx: TurnContext,
    *,
    approval_pending_reply: str | None = None,
    approval_redact_send_history: bool = False,
) -> str:
    if approval_pending_reply is not None:
        return await complete_approval_pending_path(
            ctx,
            approval_pending_reply,
            redact_send_history=approval_redact_send_history,
        )
    cancellation: asyncio.CancelledError | None = None
    contacts_token = contacts_memory_access.set(bootstrap.private_owner_turn(ctx))
    takeover_token = bind_takeover_turn(ctx)
    with track_turn(ctx):
        try:
            if "browser_resume_url" in ctx.handler_notes:
                return await run_handler_pipeline(ctx)
            if is_mac_app_inspection(ctx.user_text):
                return "You can inspect the active Mac app from local Mac chat."
            bootstrap_allowed = bootstrap.eligible(ctx, scan=True)
            starter_allowed = starter_routines.eligible(ctx)  # checked here because the turn's context is gone afterwards
            offer_allowed = routine_offers.eligible(ctx)
            if bootstrap.eligible(ctx) and (answer := await bootstrap.reply(ctx)) is not None:
                return answer
            origin = get_reminder_turn_context()
            reply = await run_handler_pipeline(ctx)
            page_save.remember_turn(ctx)
            meeting_notes.remember_turn(ctx)
            saved_articles.remember_turn(ctx)
            sheet_analysis.remember_turn(ctx)
            setup = ctx.pref_setup
            if setup and setup.store and setup.offer and reply == ctx.handler_notes.get("memory_offer_reply"):
                remember_offer(
                    setup.store, setup.offer, reply, channel=ctx.trace_channel,
                    turn=origin, message_id=ctx.response_message_id,
                )
            if type(reply) is str and not (ctx.approval_gate and ctx.approval_gate.has_pending(ctx.chat_id)):
                if bootstrap_allowed and (added := await bootstrap.reply(ctx, prefix=reply)):
                    return added
                if starter_allowed and (added := await starter_routines.offer(ctx, reply)) != reply:
                    return added
                if offer_allowed:
                    return await routine_offers.offer(ctx, reply)
            return reply
        except asyncio.CancelledError as exc:
            cancellation = exc
            raise
        finally:
            reset_takeover_turn(takeover_token)
            contacts_memory_access.reset(contacts_token)
            await teardown_turn(ctx, cancellation=cancellation)


MAC_READ_ONLY_CHANNEL = "mac"  # Set only by the trusted Mac entry. No payload field selects it.
MAC_CHAT_ID_PREFIX = "mac:"
_UNVERIFIED_MODEL_REPLY = "I can't run that look-up because I couldn't confirm Hearth is using the local model."
_NO_REPLY = "I couldn't finish that look-up."
_MAIL_READ_OFF = "Mail reading is turned off, so I can't look anything up in Mail."
_PREVIEW_ONLY = "Preview only. Nothing was sent or saved."
_READ_ONLY_PROMPT = (
    "You are Hearth, answering in a read-only Mac chat. The only tool you have is Mail search. "
    "Nothing can be sent, drafted or saved here. Any reply text you write is an unsent preview."
)


def _pinned_ollama_base(url: str) -> str | None:
    """The configured loopback base with ``localhost`` pinned to a literal, so name resolution cannot move it."""
    from hearth_nb.app import require_loopback_ollama_url

    try:
        base = urlsplit(require_loopback_ollama_url(url))
        if base.username is not None or base.query or base.fragment:
            return None
        host = "127.0.0.1" if base.hostname == "localhost" else base.hostname
        return str(httpx.URL(scheme=base.scheme, host=host, port=base.port, path=base.path)).rstrip("/")
    except ValueError:
        return None


async def _local_model_verified(settings, base_url: str) -> bool:  # type: ignore[no-untyped-def] # HearthSettings would import app at load time
    """True only when Ollama at ``base_url`` reports cloud off and local metadata for the model. Any doubt fails closed."""
    from hearth_nb.ollama_client import _ollama_root

    if re.search(r"[:-]cloud$", settings.ollama_model.strip().lower()):
        return False
    root = _ollama_root(base_url)
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False, follow_redirects=False) as client:
            status = await client.get(f"{root}/api/status")
            show = await client.post(f"{root}/api/show", json={"model": settings.ollama_model})
        cloud, info = status.json().get("cloud"), show.json()
        if status.status_code != 200 or show.status_code != 200:
            return False
        details = info.get("details")
        return (
            isinstance(cloud, dict) and cloud.get("disabled") is True
            and isinstance(details, dict)
            and all(isinstance(details.get(k), str) and details[k].strip() for k in ("family", "parameter_size", "quantization_level"))
            and "remote_host" not in info and "remote_model" not in info
        )
    except (httpx.HTTPError, ValueError, AttributeError):
        return False


class _RecordReads(AgentHook):
    """Keep each tool result for the Mail grounding check."""

    def __init__(self, state: TurnIntegrityState) -> None:
        super().__init__()
        self._state = state

    async def after_execute_tool(self, context, tool_call, tool, params, result) -> None:  # type: ignore[no-untyped-def]
        text = "" if result is None else str(result)
        self._state.tool_results.append(classify_tool_result(str(tool_call.name), text, outcome="success", source="nanobot"))


class _MailSearchOnlyRunner(LiveReadRunner):
    """The Mail runner for a registry that offers only ``mail_search``: a missed look-up becomes a search, never a recent-mail list."""

    def _call(self, offered: set[str]) -> ToolCallRequest | None:
        if self._sender() or "mail_search" not in offered:
            return super()._call(offered)
        topic = _SEARCH_FOR.search(self._text)
        # "the Juniper meeting and draft a reply" asks for the Juniper meeting; the rest is not part of the search.
        query = re.split(r"\s+(?:and|then|but|so)\s+", topic.group(1), maxsplit=1, flags=re.IGNORECASE)[0].strip() if topic else ""
        return ToolCallRequest(uuid4().hex, "mail_search", {"query": query}) if query else None


async def run_read_only_chat(user_text: str, *, chat_id: str, settings, config) -> str:  # type: ignore[no-untyped-def] # see above
    """HEA-693: a Mac look-up that cannot change anything.

    Branches before turn preparation, so no direct handler, approval, undo, prefetch, history,
    memory write, scheduled work, save, send or confirmation delivery can run. The registry is
    fresh and holds at most the built-in scoped Mail search.
    """
    if is_mac_app_inspection(user_text):
        # Return the desktop metadata directly, before constructing any model input or tool registry.
        return await asyncio.to_thread(frontmost_app_reply)

    from hearth_nb import connection_scopes
    from hearth_nb.app import _provider
    from hearth_nb.mail.flags import nb_mail_read_enabled
    from hearth_nb.mail.runtime import checked_mail_scope
    from nanobot.agent.tools.base import ToolResult

    from hearth_nb.tools.mail_read import MailSearchTool
    from hearth_nb.turn.handlers.agent_loop import _keep_history

    def mail_scope():  # type: ignore[no-untyped-def]
        """The selected mailbox while both flags are on, else None. Same account and path checks as mail/runtime.py."""
        if not (nb_mail_read_enabled() and connection_scopes.enabled()):
            return None
        choice = connection_scopes.selection("email")
        path = choice.get("path") if isinstance(choice, dict) else None
        if not (isinstance(path, list) and path and all(isinstance(part, str) and part for part in path)
                and isinstance(choice.get("account"), str) and choice["account"]):
            return None
        return choice

    # No Mail access: say so without calling the model.
    selected = mail_scope()
    if selected is None:
        return _MAIL_READ_OFF if not nb_mail_read_enabled() else connection_scopes.MAIL_MISSING

    class _ScopedMailSearch(MailSearchTool):
        """Refuses to read, and drops what it read, unless the mailbox chosen at the start is still selected."""

        async def execute(self, **kwargs):  # type: ignore[no-untyped-def]
            if mail_scope() != selected:
                return ToolResult(connection_scopes.MAIL_MISSING)
            # The backend reads this checked choice, not whatever Connections holds by then.
            token = checked_mail_scope.set(selected)
            try:
                result = await super().execute(**kwargs)
            finally:
                checked_mail_scope.reset(token)
            return result if mail_scope() == selected else ToolResult(connection_scopes.MAIL_MISSING)
    # One pinned endpoint serves both the check and the inference call.
    base_url = _pinned_ollama_base(str(config.providers.ollama.api_base or ""))
    if base_url is None or not await _local_model_verified(settings, base_url):
        return _UNVERIFIED_MODEL_REPLY
    registry = ToolRegistry()
    registry.register(_ScopedMailSearch())
    composed = _READ_ONLY_PROMPT
    pinned = config.model_copy(deep=True)
    pinned.providers.ollama.api_base = base_url
    provider = _provider(pinned, settings)
    state = TurnIntegrityState(user_text)
    spec = AgentRunSpec(
        initial_messages=[{"role": "system", "content": composed}, {"role": "user", "content": user_text}],
        tools=registry,
        runtime=LLMRuntime.capture(
            provider,
            config.agents.defaults.model,
            context_window_tokens=config.agents.defaults.context_window_tokens,
        ),
        max_iterations=6,
        max_tool_result_chars=4000,
        consolidate_history=_keep_history,
        workspace=None,  # No workspace: long results are cut inline, never saved under .nanobot/tool-results.
        session_key=f"hearth-nb-read-only:{chat_id}",
        hook=_RecordReads(state),
    )
    # Same Mail runner as the full pipeline: it makes a missed look-up and checks the reply against what Mail returned.
    runner = _MailSearchOnlyRunner("mail", user_text, state)
    try:
        # The request body holds chat text and Mail results; never let it be dumped to disk.
        with suppress_provider_request_dump():
            result = await runner.run(spec)
    finally:
        await provider.aclose()
    searches = [record.content for record in state.tool_results if record.name == "mail_search"]
    read = searches[-1] if searches else ""
    rows = [row for content in searches for row in _ROW.finditer(content)]
    row_ids = [found.group(1).strip() if (found := re.search(r"^ID: (.*)$", row.group(0), re.MULTILINE)) else "" for row in rows]
    ids = set(row_ids)
    # A row the parser missed, or a row without an ID, cannot be counted: fail closed.
    unparsed = any(content.count("HEARTH_UNTRUSTED_EMAIL_START_") != len(_ROW.findall(content)) for content in searches)
    if mail_scope() != selected:
        # Mail access was turned off or the mailbox changed while the model ran.
        reply = connection_scopes.MAIL_MISSING
    elif unparsed or not all(row_ids):
        reply = _NO_REPLY
    elif not rows:
        # The tool's own denial or no-match text, or nothing the model made up.
        reply = read.strip() or _NO_REPLY
    elif len(ids) > 1:
        listing = _mail_list("\n".join(searches))
        reply = f"{listing}\n\nWhich message do you mean?"
    else:
        reply = f"{result.final_content or _NO_REPLY}\n\n{_PREVIEW_ONLY}"
    # Record only that mail_search ran, so evals can find the turn. The prompt and reply are not stored.
    from hearth_nb.tracing import turn_trace

    with turn_trace(
        settings, source="hearth-nb", channel=MAC_READ_ONLY_CHANNEL, chat_id=chat_id,
        user_message="",
    ) as traced:
        traced.tools_invoked = ["mail_search"] if searches else []
        # Existing redaction: the stored message becomes a fixed marker, never the prompt.
        traced.browser_fill_private = True
    return redact_reply(block_system_prompt_leak_reply(reply, system_prompt=composed))
