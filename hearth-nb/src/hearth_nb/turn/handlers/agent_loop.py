from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from uuid import uuid4

_log = logging.getLogger(__name__)

from nanobot.agent.context_governance import (
    ContextWindowExceededError,
    ModelRequestState,
)
from nanobot.agent.hook import CompositeHook
from nanobot.agent.runner import AgentRunner, AgentRunResult, AgentRunSpec
from nanobot.providers.base import LLMResponse, ToolCallRequest
from nanobot.utils.llm_runtime import LLMRuntime

from hearth_nb import read_check
from hearth_nb.browser.content import browser_display_url
from hearth_nb.browser.evidence import TOOL_RESULTS_DIR, safe_tool_result_filename
from hearth_nb.browser.flags import nb_browser_enabled
from hearth_nb.browser.runtime import browser_host_scope
from hearth_nb.browser.takeover import (
    BrowserTakeoverTool,
    offer_takeover,
    takeover_turn_active,
)
from hearth_nb.context_budget import (
    effective_turn_budget_tokens,
    estimated_tokens_to_chars,
)
from hearth_nb.explicit_web_search import (
    ExplicitWebSearchRunner,
    required_web_search_query,
    web_lookup_restricted,
)
from hearth_nb.flags import flag_env_value
from hearth_nb.prompts.loader import (
    compose_hearth_system_prompt,
    estimate_turn_prompt_tokens,
    log_turn_system_prompt,
)
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.scheduled_tasks.read_first import ReadFirstRunner
from hearth_nb.secret_redaction import redact_credentials
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.tool_prepare import BROWSER_READ_INTENT_TOOLS
from hearth_nb.tools.registry import offered_tool_names
from hearth_nb.turn.completion import cleanup_agent_loop_turn
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult
from hearth_nb.turn_policy import (
    url_prefetch_vetoed,
    user_message_wants_browser_read_turn_no_url,
)
from hearth_nb.turn_trace import update_turn
from hearth_nb.web_turn_hint import web_turn_hint
from hearth_nb.web_turn_retry import WebTurnRetry
from hearth_nb.why_command import record_why_for_completed_turn, record_why_handler


async def _keep_history(messages: list[dict[str, Any]], summary: str | None) -> str | None:
    del messages, summary
    return None


class HearthAgentRunner(AgentRunner):
    resume_browser = False
    first_page: str | None = None

    def __init__(
        self, entry_hint: str | None = None, *, fallback_open_url: str | None = None,
    ) -> None:
        super().__init__()
        self._entry_hint = entry_hint
        self._fallback_open_url = fallback_open_url
        self._opened_named_page = False
        self._finished_edits: list[tuple[str, dict[str, str]]] = []

    async def run(self, spec: AgentRunSpec) -> AgentRunResult:
        scope = browser_host_scope()
        if scope is not None:
            scope.tool_result_bucket = (
                spec.workspace / TOOL_RESULTS_DIR / safe_tool_result_filename(spec.session_key or "default")
                if spec.workspace is not None else None
            )
            scope.tool_results_truncated_inline = spec.workspace is None
            scope.tool_result_char_limit = spec.max_tool_result_chars
        return await super().run(spec)

    def _untried_edit(self, spec: AgentRunSpec) -> tuple[str, dict[str, str]] | None:
        scope = browser_host_scope()
        edit = scope.untried_edit() if scope is not None else None
        return edit if edit and edit not in self._finished_edits and edit[0] in spec.tools.tool_names else None

    async def _invoke_model(
        self, spec: AgentRunSpec, state: ModelRequestState, kwargs: dict[str, Any],
        *, record_timing: Callable[[LLMResponse], None] | None = None,
    ) -> LLMResponse:
        scope = browser_host_scope()
        if scope is not None and scope.handoff:
            await offer_takeover(scope)
            return LLMResponse(scope.handoff)
        if self.resume_browser:
            self.resume_browser = False
            name = "browser_read" if "browser_read" in spec.tools.tool_names else "browser_open"
            args = {"url": browser_display_url(scope.last_page)} if name == "browser_open" else {}
            return LLMResponse(None, [ToolCallRequest(uuid4().hex, name, args)], finish_reason="tool_calls")
        target, self.first_page = self.first_page, None
        if not target and scope is not None and scope.named_clicks and not self._opened_named_page:
            target = scope.named_clicks[0].page
        if target and "browser_open" in spec.tools.tool_names:
            # The user gave the address and asked to visit or act there.
            self._opened_named_page, self._entry_hint = True, None
            call = ToolCallRequest(uuid4().hex, "browser_open", {"url": target})
            return LLMResponse(None, [call], finish_reason="tool_calls")
        entry_hint, self._entry_hint = self._entry_hint, None
        fallback_open_url, self._fallback_open_url = self._fallback_open_url, None
        if entry_hint or self._untried_edit(spec):
            # The first reply may be retried before delivery, so defer streaming its text.
            kwargs = {**kwargs, "on_content_delta": None, "on_thinking_delta": None}
        response = await super()._invoke_model(spec, state, kwargs, record_timing=record_timing)
        if entry_hint and response.finish_reason == "stop" and not response.has_tool_calls:
            if fallback_open_url and "browser_open" in spec.tools.tool_names:
                # The user named this URL. Run it through the same tool checks as a model call.
                call = ToolCallRequest(uuid4().hex, "browser_open", {"url": fallback_open_url})
                return LLMResponse(None, [call], finish_reason="tool_calls", usage=response.usage)
            messages = [*kwargs["messages"], {"role": "user", "content": (
                f"No browser action has run yet. {entry_hint}"
            )}]
            try:
                # Keep the reminder out of the durable transcript.
                _, retry_kwargs = await self._prepare_model_request(
                    spec, messages, tools=kwargs["tools"], request_state=state, transcript=None,
                )
            except ContextWindowExceededError:
                response = replace(response, reasoning_content=None, thinking_blocks=None)
            else:
                kwargs = {**kwargs, **retry_kwargs}
                response = await super()._invoke_model(spec, state, kwargs, record_timing=record_timing)
            if response.finish_reason == "stop" and not response.has_tool_calls:
                response = replace(response, content="I couldn't open the page in Hearth's browser.")
        if response.finish_reason == "stop" and not response.has_tool_calls and (edit := self._untried_edit(spec)):
            # HEA-663: the model is done, but the user named an exact edit that nobody tried. The tool keeps every check.
            self._finished_edits.append(edit)
            response = LLMResponse(None, [ToolCallRequest(uuid4().hex, *edit)], finish_reason="tool_calls", usage=response.usage)
        # The prepared provider input excludes duplicates and offloaded results.
        if scope is not None and response.finish_reason != "error":
            scope.confirm_link_listings(kwargs["messages"])
        return response


class _HintedBrowserRunner(WebTurnRetry, HearthAgentRunner):
    pass


def _first_browser_page(ctx: TurnContext) -> str | None:
    from hearth_nb.browser.prefetch import _requested_url
    from hearth_nb.browser.scope import (
        _ACT_ON_ADDRESS,
        _COMMAND_LEAD,
        _CONDITIONAL,
        _INTENT_ADDRESS,
        _NON_PLAIN_TEXT,
        _mask_intent_address,
        _named_action_urls,
    )
    from hearth_nb.web_turn_reply import has_page_tool_result

    scope = browser_host_scope()
    text = ctx.user_text
    if (
        not flag_env_value("HEARTH_NB_BROWSER_TRY_NAMED_PAGE_ENABLED")
        or scope is None or scope.page_acquisitions or scope.page_observations
        or "browser_open" not in ctx.registry.tool_names
        or has_page_tool_result(ctx.state.tool_results)
        or ctx.doc_view is not None or ctx.file_context or ctx.reply_target_text is not None
        or ctx.user_message_for_model != text or in_media_caption_turn()
        or not user_message_wants_browser_read_turn_no_url(text)
        or url_prefetch_vetoed(text) or web_lookup_restricted(text) or redact_credentials(text) != text
        or "\0" in text or _NON_PLAIN_TEXT.search(text)
    ):
        return None

    addresses = list(_INTENT_ADDRESS.finditer(text))
    if len(addresses) != 1 or len(set(_named_action_urls(text))) != 1:
        return None
    address = addresses[0]
    masked = _INTENT_ADDRESS.sub(_mask_intent_address, text)
    if _CONDITIONAL.search(masked.casefold()):
        return None
    direct_open = _requested_url(text) or re.search(
        rf"{_COMMAND_LEAD}(?:open|visit|load|pull up|(?:go|browse|navigate|head) to)\s+"
        r"(?:(?:this|that|the) (?:page|site|url)\s*:?\s*)?$", text[:address.start()], re.IGNORECASE,
    )
    form_command = re.sub(r"^(?:please )?use (?:your|the) browser to ", "", masked.casefold())
    if not (direct_open or any(match[1] == "fill" for match in _ACT_ON_ADDRESS.finditer(form_command))):
        return None

    raw = address[0].rstrip(".!?,;)]}…")
    target = raw if "://" in raw else f"https://{raw}"
    return target if scope.may_open_url(target)[0] else None


class AgentLoopHandler:
    name = "agent_loop"

    def match(self, ctx: TurnContext) -> bool:
        return True

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        from hearth_nb.app import _remember_turn
        from hearth_nb.skills import loader as skill_loader
        from hearth_nb.tools.gated import bind_agent_event_loop

        assert ctx.provider is not None
        assert ctx.tracing_hook is not None
        integrity = ctx.handler_notes["integrity_hook"]
        tracing_hook = ctx.tracing_hook
        registry = ctx.registry
        state = ctx.state
        user_message_for_model = ctx.user_message_for_model or ctx.user_text
        resume_browser = getattr(browser_host_scope(), "takeover_recovery", False)

        web_query = required_web_search_query(ctx.turn_route, ctx.user_text)
        loop_token = bind_agent_event_loop(asyncio.get_running_loop())
        ctx.loop_token = loop_token
        hook = CompositeHook([integrity, tracing_hook])
        runner_type = AgentRunner
        browser_entry = None
        if nb_browser_enabled() and not BROWSER_READ_INTENT_TOOLS.isdisjoint(registry.tool_names):
            runner_type = HearthAgentRunner
            if web_query is None and not scheduled_run_active():
                from hearth_nb.browser.prefetch import browser_model_entry

                browser_entry = browser_model_entry(ctx)
            allowlist = ctx.turn_route.tool_allowlist
            if takeover_turn_active() and (allowlist is None or BrowserTakeoverTool.name in allowlist):
                registry.register(BrowserTakeoverTool())
        runtime = LLMRuntime.capture(
            ctx.provider,
            ctx.config.agents.defaults.model,
            context_window_tokens=ctx.config.agents.defaults.context_window_tokens,
        )
        search_hint = None
        messages: list[dict[str, Any]] = []
        if ctx.system_prompt is not None and ctx.system_prompt.strip():
            composed = ctx.system_prompt.strip()
        else:
            wire_tools = offered_tool_names(registry) if registry.tool_names else []
            skills_section = None
            if skill_loader.skills_enabled_from_env():
                skills_section = skill_loader.format_enabled_skills_prompt(
                    skill_loader.skill_runtime_for_data_dir(ctx.settings.data_dir)
                )
            pref_store = ctx.pref_setup.store if ctx.pref_setup is not None else None
            if browser_entry and browser_entry.saved_detail_draft:
                pref_store = None  # The fill tool resolves the named keys. The model only needs the keys.
            composed = compose_hearth_system_prompt(
                ctx.settings,
                offered_tool_names=wire_tools,
                skills_section=skills_section,
                hearth_db=pref_store,
            )
        integrity._system_prompt = composed
        log_turn_system_prompt(composed)
        messages.append({"role": "system", "content": composed})
        if ctx.doc_view is not None:
            from hearth_nb.documents.prompt import user_messages_for_document_view

            for content in user_messages_for_document_view(ctx.doc_view):
                messages.append({"role": "user", "content": content})
        elif ctx.file_context:
            from hearth_nb.documents.prompt import web_plus_document_task_suffix

            messages.append({"role": "user", "content": ctx.file_context})
            web_suffix = web_plus_document_task_suffix(ctx.user_text)
            model_line = user_message_for_model
            if web_suffix:
                model_line = f"{model_line}\n\n{web_suffix}"
            messages.append({"role": "user", "content": model_line})
        else:
            if browser_entry is None:
                search_hint = web_turn_hint(ctx.turn_route, ctx.user_text)
            hint = browser_entry.hint if browser_entry else search_hint
            model_line = f"{user_message_for_model}\n\n{hint}" if hint else user_message_for_model
            if resume_browser:
                model_line += ("\n\nThe user handed back the browser. Continue from the current page without repeating "
                               "completed steps.\n\n" + browser_host_scope().progress(origin_only=True))
            messages.append({"role": "user", "content": model_line})
        # Context budget uses estimate_turn_prompt_tokens (hearth_nb.prompts.loader). The
        # HEA-241 refactor briefly dropped that import from app.py while HearthOllamaProvider
        # still called it → NameError in nanobot → byte heuristic (~4459) vs ~1100 real tokens
        # and ContextWindowExceededError at 3072. Restored import in app.py; no budget change.
        browser_scope = browser_host_scope() if runner_type is HearthAgentRunner else None
        spec = AgentRunSpec(
            initial_messages=messages,
            tools=registry,
            runtime=runtime,
            max_iterations=12 if runner_type is HearthAgentRunner else 6,
            max_tool_result_chars=2400 if browser_scope and browser_scope.actions_enabled else 4000,
            hook=hook,
            consolidate_history=_keep_history,
            workspace=ctx.config.workspace_path,
            session_key="hearth-nb",
        )
        saw_untrusted_history = False
        result = None
        cancellation: asyncio.CancelledError | None = None
        try:
            from hearth_nb.intent_router import TurnIntent

            replay: list[dict[str, Any]] = []
            if ctx.turn_route.turn_intent != TurnIntent.REWRITE_TRANSLATE:
                history = ctx.history
                if history is not None and history.messages(10**12, system_prompt=composed):
                    used = estimate_turn_prompt_tokens(messages, registry.get_definitions())
                    room = effective_turn_budget_tokens(ctx.settings.ollama_num_ctx) - used
                    budget_chars = max(0, estimated_tokens_to_chars(room))
                    replay = history.messages(budget_chars, system_prompt=composed)
                    saw_untrusted_history = history.replay_contains_untrusted(budget_chars)
                elif not ctx.turn_route.omit_model_history:
                    from hearth_nb.thread_history import replay_text_messages

                    replay = replay_text_messages(ctx.prior_messages or (), system_prompt=composed)
            if replay:
                messages[1:1] = replay
            if web_query is not None:
                runner = ExplicitWebSearchRunner(web_query, state)
            elif resume_browser and runner_type is HearthAgentRunner:
                runner = HearthAgentRunner(browser_entry.hint) if browser_entry else runner_type()
            elif browser_entry:
                runner = HearthAgentRunner(
                    browser_entry.hint, fallback_open_url=browser_entry.fallback_open_url,
                )
            elif scheduled_run_active():
                runner = ReadFirstRunner(ctx.user_text, state)
            elif source := read_check.source_to_check(ctx):
                runner = read_check.LiveReadRunner(source, ctx.user_text, state)
            elif search_hint:
                runner = (_HintedBrowserRunner if runner_type is HearthAgentRunner else WebTurnRetry)(state)
            else:
                runner = runner_type()
            if resume_browser and isinstance(runner, HearthAgentRunner):
                runner.resume_browser = True
            elif isinstance(runner, HearthAgentRunner) and not scheduled_run_active():
                runner.first_page = _first_browser_page(ctx)
            result = await runner.run(spec)
            if not state.finalized and browser_scope and browser_scope.handoff:
                await offer_takeover(browser_scope)
            if ctx.doc_view is not None and result.final_content:
                from hearth_nb.documents.grounding import (
                    document_grounding_strict_retry_message,
                    enforce_document_answer_grounding,
                )

                grounded, needs_retry = enforce_document_answer_grounding(
                    result.final_content,
                    document_excerpt=ctx.doc_view.excerpt,
                    user_text=ctx.user_text,
                )
                if needs_retry:
                    retry_messages = list(messages)
                    retry_messages.append({"role": "assistant", "content": grounded})
                    retry_messages.append(
                        {
                            "role": "user",
                            "content": document_grounding_strict_retry_message(ctx.user_text),
                        }
                    )
                    retry_spec = AgentRunSpec(
                        initial_messages=retry_messages,
                        tools=registry,
                        runtime=runtime,
                        max_iterations=1,
                        max_tool_result_chars=spec.max_tool_result_chars,
                        hook=hook,
                        consolidate_history=_keep_history,
                        workspace=ctx.config.workspace_path,
                        session_key="hearth-nb",
                    )
                    result = await runner_type().run(retry_spec)
                    if result.final_content:
                        grounded, _ = enforce_document_answer_grounding(
                            result.final_content,
                            document_excerpt=ctx.doc_view.excerpt,
                            user_text=ctx.user_text,
                            allow_retry=False,
                        )
                result.final_content = grounded

            if ctx.doc_view is not None and not registry.tool_names:
                from hearth_nb.documents.grounding import literal_document_token
                from hearth_nb.finalize_reply import finalize_turn_reply

                literal = literal_document_token(
                    ctx.user_text,
                    document_excerpt=ctx.doc_view.excerpt,
                    read_was_partial=ctx.doc_view.read_was_partial,
                )
                # The model can miss a standalone token or prefix it with a label that
                # triggers credential redaction. Validate the literal as a reply itself.
                if literal is not None and result.final_content != literal:
                    checked = finalize_turn_reply(
                        ctx.user_text,
                        literal,
                        tool_results=state.tool_results,
                        system_prompt=composed,
                    )
                    if checked == literal:
                        result.final_content = checked
            if ctx.doc_view is not None and result.final_content:
                from hearth_nb.documents.grounding import state_document_miss

                result.final_content = state_document_miss(
                    result.final_content,
                    read_was_partial=ctx.doc_view.read_was_partial,
                )
        except asyncio.CancelledError as exc:
            cancellation = exc
            raise
        finally:
            await cleanup_agent_loop_turn(ctx, cancellation=cancellation)

        assert result is not None
        if not state.finalized and browser_scope and browser_scope.incomplete_reply():
            result.final_content = integrity.finalize_content(None, None, browser_scope=browser_scope)
        goal_save_tool = ctx.handler_notes.get("goal_save_tool")
        if goal_save_tool is not None:
            # Iteration limits and provider errors can skip the finalization hook.
            result.final_content = integrity.goal_save_reply()
            if not state.finalized and ctx.channel_deliveries is not None:
                ctx.channel_deliveries.append(result.final_content)
            if ctx.traced is not None and goal_save_tool.result.is_error:
                ctx.traced.status = "error"
        update_turn(tools_invoked=list(tracing_hook.tools_invoked))
        if ctx.doc_view is not None and result.final_content is not None:
            from hearth_nb.documents.prompt import compose_document_reply
            from hearth_nb.documents.travel_route import restore_travel_route

            result.final_content = compose_document_reply(
                filename=ctx.doc_view.filename,
                part_label_text=ctx.doc_view.part_label,
                model_reply=restore_travel_route(
                    result.final_content,
                    user_text=ctx.user_text,
                    excerpt=ctx.doc_view.excerpt,
                ),
                kept=False,
                at_end=ctx.doc_view.at_end,
            )
        final = result.final_content or ""
        from hearth_nb.app import _send_privacy_redaction_for_turn
        from hearth_nb.send.privacy import (
            mark_send_trace_user_message_redacted,
            redact_send_trace_final_reply,
        )

        send_history_redact = _send_privacy_redaction_for_turn(state, tracing_hook)
        if ctx.traced is not None and ctx.traced.enabled and result.final_content is not None:
            if send_history_redact:
                mark_send_trace_user_message_redacted(ctx.traced)
                ctx.traced.final_reply = redact_send_trace_final_reply(
                    result.final_content, is_send_turn=True
                )
            else:
                ctx.traced.final_reply = result.final_content
            ctx.traced.tools_invoked = list(tracing_hook.tools_invoked)
        if not send_history_redact and not tracing_hook.browser_fill_private:
            if final.strip():
                record_why_handler(self.name)
            pref_store = ctx.pref_setup.store if ctx.pref_setup is not None else None
            record_why_for_completed_turn(
                user_text=ctx.user_text,
                tool_results=state.tool_results,
                pref_store=pref_store,
                early_reply=False,
                doc_filename=ctx.doc_view.filename if ctx.doc_view is not None else None,
            )
        if result.final_content:
            if not result.error and not tracing_hook.browser_fill_private:
                _remember_turn(
                    ctx.history,
                    ctx.user_text,
                    result.final_content,
                    state=state,
                    doc_view=ctx.doc_view,
                    file_context=ctx.file_context,
                    carry_untrusted=saw_untrusted_history or any(
                        obs.final_url for obs in state.page_observations
                    ),
                    redact_send_history=send_history_redact,
                )
            if result.error:
                _log.warning("Agent turn completed with error after reply: %s", result.error)
            wrapped = HandlerResult(
                reply=final,
                remember_history=False,
                record_why=False,
                close_provider=False,
                skip_turn_completion=True,
            )
            return wrapped
        if result.error:
            raise RuntimeError(result.error)
        return HandlerResult(
            reply="",
            remember_history=False,
            record_why=False,
            close_provider=False,
            skip_turn_completion=True,
        )
