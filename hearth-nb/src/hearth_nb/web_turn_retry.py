"""HEA-517: ask the model once more when a hinted web turn ends without an answer.

With the search hint in place the local model still sometimes replies that it has no web
access, or stops after the results on "Let me get more details from that page". Each of the
two gets one reminder per turn. Code never runs the search: the model still decides.
Only turns that got the hint are covered, so everything that withholds it also applies here.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from nanobot.agent.context_governance import ContextWindowExceededError, ModelRequestState
from nanobot.agent.runner import AgentRunner, AgentRunSpec
from nanobot.providers.base import LLMResponse

from hearth_nb.browser.runtime import browser_host_scope
from hearth_nb.integrity_hook import TurnIntegrityState
from hearth_nb.tool_prepare import SEARCH_WEB_TOOL_NAME

SEARCH_NOW = (
    "No search has run yet, and you do have web access through the search_web tool. "
    "Call search_web now with the public topic of my request."
)
ANSWER_NOW = (
    "Nothing more happens after your reply, so do not end with what you will do next. "
    "Answer my request now from the search results above. If they do not contain the answer, "
    "either call a tool now or say you could not verify it."
)

_PROMISE = re.compile(
    r"^(?:(?:now|next|first|so|okay|ok),?\s+)?"
    r"(?:let me|let's|i'll|i will|i'm going to|i am going to|i need to)\s+(?!know\b)"
    r"(?:\w+\s+){0,2}?(?:get|check|look|open|search|read|fetch|find|pull|see|try|visit|review|gather)\b[^?\"”]*$",
    re.IGNORECASE,
)


def ends_on_promise(text: str) -> bool:
    """True when the last sentence only says what the model is about to do."""
    sentences = [one.strip() for one in re.split(r"(?<=[.!?:])\s+|\n+", text.replace("’", "'")) if one.strip()]
    return bool(sentences) and _PROMISE.match(sentences[-1]) is not None


class WebTurnRetry(AgentRunner):
    """Mix in before the runner the turn would use anyway."""

    def __init__(self, integrity_state: TurnIntegrityState) -> None:
        super().__init__()
        self._integrity = integrity_state
        self._reminders = {SEARCH_NOW, ANSWER_NOW}

    def _reminder(self, response: LLMResponse) -> str | None:
        if response.finish_reason != "stop" or response.has_tool_calls:
            return None
        scope = browser_host_scope()
        if scope is not None and scope.handoff:
            return None  # the reply asks the user to take over the browser
        if not self._integrity.tool_results:
            reminder = SEARCH_NOW
        elif (
            any(record.name == SEARCH_WEB_TOOL_NAME for record in self._integrity.tool_results)
            and ends_on_promise(response.content or "")
        ):
            reminder = ANSWER_NOW
        else:
            return None
        return reminder if reminder in self._reminders else None

    async def _invoke_model(
        self, spec: AgentRunSpec, state: ModelRequestState, kwargs: dict[str, Any],
        *, record_timing: Callable[[LLMResponse], None] | None = None,
    ) -> LLMResponse:
        response = await super()._invoke_model(spec, state, kwargs, record_timing=record_timing)
        reminder = self._reminder(response)
        if reminder is None or not kwargs.get("tools") or SEARCH_WEB_TOOL_NAME not in spec.tools.tool_names:
            return response
        self._reminders.discard(reminder)
        asked = state.messages
        try:
            # Keep the reminder out of the durable transcript.
            _, retry_kwargs = await self._prepare_model_request(
                spec, [*kwargs["messages"], {"role": "user", "content": reminder}],
                tools=kwargs["tools"], request_state=state, transcript=None,
            )
        except ContextWindowExceededError:
            return response
        retried = await super()._invoke_model(
            spec, state, {**kwargs, **retry_kwargs}, record_timing=record_timing,
        )
        # Nanobot builds the turn's next request on this one. By then the reminder is out of date.
        state.messages = asked
        if retried.has_tool_calls or (retried.finish_reason == "stop" and (retried.content or "").strip()):
            return retried
        return response
