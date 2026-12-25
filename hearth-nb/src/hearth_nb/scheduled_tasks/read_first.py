"""An unattended report must come from a real read (HEA-519).

The local model sometimes answers a mail or calendar routine without calling the reader: it repeats an older
report from the chat, or invents one. Nobody is there to notice. So when it tries to finish without a read,
that draft is dropped and code makes the read, as ``ExplicitWebSearchRunner`` does for web searches.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from nanobot.agent.context_governance import ModelRequestState
from nanobot.agent.runner import AgentRunner, AgentRunSpec
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb.calendar_read import CALENDAR_READ_TOOL_NAMES, user_message_requests_calendar_read
from hearth_nb.integrity_hook import TurnIntegrityState
from hearth_nb.mail import MAIL_READ_TOOL_NAMES
from hearth_nb.mail.runtime import user_message_requests_mail_read

# An extra read is harmless here, so these are wider than the checks for a live chat.
_MAIL = re.compile(r"\b(?:e-?mails|inbox|mailbox|my\s+(?:\w+\s+)?e?-?mail)\b", re.I)
_CALENDAR = re.compile(r"\b(?:calendar|agenda|my\s+(?:\w+\s+)?(?:meetings|appointments|schedule|day))\b", re.I)
_READERS = {
    "mail": MAIL_READ_TOOL_NAMES | {"search_email", "gmail_read_recent"},
    "calendar": CALENDAR_READ_TOOL_NAMES,
}


def sources_needed(text: str) -> list[str]:
    needed = ["mail"] if _MAIL.search(text) or user_message_requests_mail_read(text) else []
    return needed + (["calendar"] if _CALENDAR.search(text) or user_message_requests_calendar_read(text) else [])


class ReadFirstRunner(AgentRunner):
    def __init__(self, text: str, state: TurnIntegrityState) -> None:
        super().__init__()
        self._text, self._integrity = text, state
        self._forced: set[str] = set()

    def _read(self, source: str) -> list[bool]:
        """Whether each read of this source worked."""
        return [record.status != "error" for record in self._integrity.tool_results if record.name in _READERS[source]]

    def _call(self, source: str, offered: set[str]) -> ToolCallRequest:
        if source == "calendar":
            return ToolCallRequest(uuid4().hex, "list_calendar_events", {})  # it takes the day from the request
        name = next(n for n in ("mail_list_recent", "gmail_read_recent") if n in offered)
        return ToolCallRequest(uuid4().hex, name, {})

    async def _invoke_model(
        self, spec: AgentRunSpec, state: ModelRequestState, kwargs: dict[str, Any],
        *, record_timing: Callable[[LLMResponse], None] | None = None,
    ) -> LLMResponse:
        response = await super()._invoke_model(spec, state, kwargs, record_timing=record_timing)
        if response.should_execute_tools or response.finish_reason in {"error", "refusal", "content_filter"}:
            return response
        needed, offered = sources_needed(self._text), set(spec.tools.tool_names)
        can_read = {"mail": bool(offered & {"mail_list_recent", "gmail_read_recent"}), "calendar": "list_calendar_events" in offered}
        unread = [source for source in needed if not self._read(source)]
        if todo := [source for source in unread if can_read[source] and source not in self._forced and kwargs.get("tools")]:
            self._forced.update(todo)
            return LLMResponse(content=None, tool_calls=[self._call(source, offered) for source in todo],
                               finish_reason="tool_calls", usage=response.usage)
        if needed and not any(any(self._read(source)) for source in needed):
            return LLMResponse(f"I couldn't check your {' or '.join(needed)} this time.", usage=response.usage)
        return response
