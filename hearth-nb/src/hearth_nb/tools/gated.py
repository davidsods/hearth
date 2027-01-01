"""Approval hold inside ``Tool.execute`` (nanobot hooks cannot veto — HEA-131)."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import secrets
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Coroutine

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.approval_prompt import approval_summary_for_gated_tool
from hearth_nb.approvals import ApprovalGate, ImpactTag
from hearth_nb.browser.actions import _BrowserActionTool
from hearth_nb.file_organize import (
    APPLY_FILE_ORGANIZE_PLAN_TOOL_NAME,
    BOUND_HASH_PAYLOAD_KEY,
    BOUND_PLAN_PAYLOAD_KEY,
)
from hearth_nb.progress import notify_mac_tool_start
from hearth_nb.reminders.routing import REMINDER_TOOL_NAMES

_ORGANIZE_TOOL_NAME = APPLY_FILE_ORGANIZE_PLAN_TOOL_NAME
_SCHEDULED_TOOL_NAMES = frozenset({"schedule_task", "unschedule_task"})

_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hearth-nb-approval")
_AGENT_LOOP: contextvars.ContextVar[asyncio.AbstractEventLoop | None] = contextvars.ContextVar(
    "hearth_nb_agent_loop",
    default=None,
)
_SHORTCUT_RUN_TOKENS: set[str] = set()
_APPROVAL_PAYLOAD_META = frozenset({
    "impact",
    "summary",
    "action_id",
    "supersedes_action_id",
    "confirm_shown",
    "confirm_delivered_at",
    "confirm_prompt",
    "_hearth_shortcut_approved",
    "shortcut_uuid",
})


def register_shortcut_run_token(token: str) -> None:
    _SHORTCUT_RUN_TOKENS.add(token)


def shortcut_execution_is_approved(token: object) -> bool:
    """True only for a token minted when the gate wrapped ``run_shortcut``."""
    return isinstance(token, str) and token in _SHORTCUT_RUN_TOKENS


def bind_agent_event_loop(loop: asyncio.AbstractEventLoop | None) -> contextvars.Token[asyncio.AbstractEventLoop | None]:
    return _AGENT_LOOP.set(loop)


def run_async_approval(coro: Coroutine[Any, Any, str]) -> str:
    """Run async work from a synchronous approval executor."""
    if (agent_loop := _AGENT_LOOP.get()) is not None:
        future = asyncio.run_coroutine_threadsafe(coro, agent_loop)
        return future.result(timeout=120)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    ctx = contextvars.copy_context()
    return _pool.submit(lambda: ctx.run(asyncio.run, coro)).result()


_UNTRUSTED_HEARTH_TOOL_KEYS = frozenset({
    "_hearth_chat_id",
    "_hearth_user_turn_text",
    "_hearth_source_message_id",
})


def strip_untrusted_hearth_tool_keys(kwargs: dict[str, Any]) -> None:
    """Drop model-supplied hearth metadata; server injection replaces these keys."""
    for key in _UNTRUSTED_HEARTH_TOOL_KEYS:
        kwargs.pop(key, None)


class ApprovalGatedTool(Tool):
    def __init__(
        self,
        inner: Tool,
        *,
        gate: ApprovalGate,
        chat_id: str,
        impact: ImpactTag | None = None,
    ) -> None:
        self._inner = inner
        self._gate = gate
        self._chat_id = chat_id
        self._impact = impact
        self._run_token = ""
        if inner.name == "run_shortcut":
            self._run_token = secrets.token_hex(16)
            register_shortcut_run_token(self._run_token)
        if impact is not None:
            self._gate.register_executor(inner.name, self._run_after_yes)

    @property
    def inner(self) -> Tool:
        return self._inner

    @property
    def name(self) -> str:
        return self._inner.name

    @property
    def description(self) -> str:
        return self._inner.description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._inner.parameters

    def _impact_for(self, kwargs: dict[str, Any]) -> ImpactTag | None:
        if self._inner.name == "run_shortcut":
            return ImpactTag.OUTBOUND
        if self._impact is None:
            return None
        return self._impact

    def _server_reminder_turn_kwargs(self) -> dict[str, Any]:
        from hearth_nb.reminders.runtime import get_reminder_turn_context

        ctx = get_reminder_turn_context()
        if ctx is None:
            return {}
        extra: dict[str, Any] = {}
        if ctx.user_turn_text:
            extra["_hearth_user_turn_text"] = ctx.user_turn_text
        if ctx.source_message_id:
            extra["_hearth_source_message_id"] = ctx.source_message_id
        return extra

    def _inject_server_hearth_kwargs(self, kwargs: dict[str, Any]) -> None:
        strip_untrusted_hearth_tool_keys(kwargs)
        if self._inner.name in REMINDER_TOOL_NAMES or self._inner.name == _ORGANIZE_TOOL_NAME:
            kwargs["_hearth_chat_id"] = self._chat_id
            if self._inner.name in REMINDER_TOOL_NAMES:
                kwargs.update(self._server_reminder_turn_kwargs())
        else:
            kwargs.setdefault("_hearth_chat_id", self._chat_id)

    def _kwargs_for_inner(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        inner_kw = dict(kwargs)
        if self._inner.name not in REMINDER_TOOL_NAMES:
            keep_hearth = {
                "_hearth_shortcut_approved",
                "_hearth_send_delivery_token",
            }
            if self._inner.name in _SCHEDULED_TOOL_NAMES | {"create_event", "update_event"}:
                keep_hearth.add("_hearth_chat_id")  # server-injected; binds the job to its chat
            if self._inner.name == _ORGANIZE_TOOL_NAME:
                keep_hearth |= {
                    "_hearth_chat_id",
                    "_hearth_source_message_id",
                    BOUND_PLAN_PAYLOAD_KEY,
                    BOUND_HASH_PAYLOAD_KEY,
                }
            for key in list(inner_kw):
                if key.startswith("_hearth_") and key not in keep_hearth:
                    inner_kw.pop(key)
        return inner_kw

    async def _run_inner(self, **kwargs: Any) -> str:
        from hearth_nb.fetch_relevance import FetchedPageToolResult

        kwargs = dict(kwargs)
        self._inject_server_hearth_kwargs(kwargs)
        out = self._inner.execute(**self._kwargs_for_inner(kwargs))
        if inspect.isawaitable(out):
            out = await out
        return out if isinstance(out, FetchedPageToolResult) else str(out)

    def _run_after_yes(self, payload: dict[str, Any]) -> str:
        if self._inner.name == "run_shortcut":
            skip = _APPROVAL_PAYLOAD_META | {"_hearth_chat_id"}
        elif self._inner.name == _ORGANIZE_TOOL_NAME or self._inner.name in _SCHEDULED_TOOL_NAMES:
            skip = {"impact", "summary"}
        else:
            skip = {"impact", "summary", "_hearth_chat_id"}
        args = {k: v for k, v in payload.items() if k not in skip}
        if self._inner.name == "run_shortcut" and self._run_token:
            args["_hearth_shortcut_approved"] = self._run_token
        if self._inner.name == "send_outbound_message":
            from hearth_nb.send.delivery_approval import mint_send_delivery_token_for_claimed_approval

            token = mint_send_delivery_token_for_claimed_approval(args)
            args["_hearth_send_delivery_token"] = token
        return run_async_approval(self._run_inner(**args))

    def validate_params(self, params: dict[str, Any]) -> list[str]:
        if isinstance(self._inner, _BrowserActionTool):
            return self._inner.validate_params(params)
        return super().validate_params(params)

    async def execute(self, **kwargs: Any) -> ToolResult:
        from hearth_nb.channels.telegram_progress import notify_telegram_tool_start

        notify_mac_tool_start(self._inner.name)
        if isinstance(self._inner, _BrowserActionTool):
            await notify_telegram_tool_start(self._inner.name)
            return await self._inner.execute_with_gate(self._gate, self._chat_id, kwargs)
        kwargs = dict(kwargs)
        self._inject_server_hearth_kwargs(kwargs)
        await notify_telegram_tool_start(self._inner.name)
        impact = self._impact_for(kwargs)
        if impact is None:
            result = await self._run_inner(**kwargs)
            return result if isinstance(result, ToolResult) else ToolResult(result)
        if self._inner.name in {"create_event", "update_event"}:
            from hearth_nb.calendar_write import (
                calendar_gated_preapproval,
                ground_create_event_kwargs_from_turn,
            )

            if self._inner.name == "create_event":
                # The model has no clock: bind start/title to the user's words (HEA-97).
                kwargs = ground_create_event_kwargs_from_turn(kwargs)
            blocked = calendar_gated_preapproval(self._inner.name, kwargs)
            if blocked is not None:
                return ToolResult(blocked)
        stored = dict(kwargs)
        if self._inner.name == "update_reminder":
            # The turn text is gone by the time of "yes": bind the due time now.
            from hearth_nb.reminders.runtime import default_user_timezone, resolve_request_due_time
            from hearth_nb.reminders.when import mentions_new_time

            due = resolve_request_due_time(
                user_text=str(stored.get("_hearth_user_turn_text") or ""),
                due_iso=stored.get("due_iso"),
                tz_name=default_user_timezone(),
            )
            if not isinstance(due, str):
                stored["due_iso"] = due.due_at_utc.isoformat()
            elif stored.get("new_title") and not mentions_new_time(str(stored.get("_hearth_user_turn_text") or "")):
                stored.pop("due_iso", None)  # only the title changes
            else:
                return ToolResult(due)
        if self._inner.name == _ORGANIZE_TOOL_NAME:
            from hearth_nb.file_organize import attach_bound_plan_to_payload
            from hearth_nb.file_organize_errors import FileOrganizeValidationError

            try:
                attach_bound_plan_to_payload(stored)
            except FileOrganizeValidationError as exc:
                return ToolResult(exc.user_message)
        summary = approval_summary_for_gated_tool(self._inner.name, stored)
        stored.pop("summary", None)
        if self._inner.name == "run_shortcut":
            stored.pop("_hearth_shortcut_approved", None)
            from hearth_nb.tools.shortcuts import resolve_shortcut_name

            resolved, resolve_err = resolve_shortcut_name(str(stored.get("name") or ""))
            if resolve_err:
                return ToolResult(resolve_err)
            assert resolved is not None
            stored["name"] = resolved.name
            stored["shortcut_uuid"] = resolved.identifier
        summary = approval_summary_for_gated_tool(self._inner.name, stored)
        stored["summary"] = summary
        stored["_hearth_chat_id"] = self._chat_id
        from hearth_nb.approvals import current_approval_user_id

        prompt = self._gate.request(
            self._chat_id,
            action_type=self._inner.name,
            impact=impact,
            summary=summary,
            payload=stored,
            user_id=current_approval_user_id(self._chat_id),
        )
        return ToolResult(
            "APPROVAL_REQUIRED — do not claim the action completed. "
            f"Tell the user: {prompt}"
        )
