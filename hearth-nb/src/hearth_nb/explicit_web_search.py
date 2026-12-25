"""Enforce public-web lookup when a routed search turn would otherwise answer from memory."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from nanobot.agent.context_governance import ModelRequestState
from nanobot.agent.runner import AgentRunSpec, AgentRunner
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb.flags import flag_env_value
from hearth_nb.integrity_hook import TurnIntegrityState
from hearth_nb.intent_router import TurnIntent, _private_target_on_router_failure, _unquoted_lookup
from hearth_nb.research_turn import _urls_from_search_body
from hearth_nb.secret_redaction import redact_credentials
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.tool_prepare import SEARCH_WEB_TOOL_NAME, WEB_INTENT_TOOLS
from hearth_nb.turn_policy import TurnRoute, web_lookup_vetoed
from hearth_nb.web_citations import split_displayed_page
from hearth_nb.web_content_sanitize import page_plaintext_from_tool_payload
from hearth_nb.web_turn_reply import grounded_fallback_from_page

_WEB_SOURCE = r"(?:(?:on\s+)?the\s+(?:web|internet)|online)"
_REQUEST_START = r"(?:^|[.!?;\n])\s*(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
_TOPIC_TEXT = r"(?:[^.!?;\n]|\.(?=\S))*"
_SEARCH_REQUEST = re.compile(
    rf"{_REQUEST_START}(?:(?:search|check|browse|look|use)\s+{_WEB_SOURCE}|google)\b"
    r"(?:\s+(?:for|to\s+(?:find|check|look\s+up))\b)?"
    rf"[ \t]*(?P<after>{_TOPIC_TEXT})"
    rf"|{_REQUEST_START}(?:look\s+(?:(?:it|that|this|them)\s+)?up|find|check|search\s+for)\b"
    rf"(?P<before>{_TOPIC_TEXT}?)\s+{_WEB_SOURCE}\b(?:\s+for\b)?[ \t]*(?P<tail>{_TOPIC_TEXT})",
    re.IGNORECASE,
)
_TOPIC_END = re.compile(
    r"(?:^|,?\s+)(?:but|then|and\s+(?:then|tell|show|share|cite))\b", re.IGNORECASE,
)
_COURTESY = re.compile(r"\s+(?:for\s+me|please)$", re.IGNORECASE)
_CONTEXT_REFERENCE = re.compile(
    r"(?:it|that|this|them|me|please|(?:the|this|that)\s+"
    r"(?:above|attached|previous|same|document|attachment|file|message|question)\b.*?)",
    re.IGNORECASE,
)
_PRIVATE_OR_OFFLINE = re.compile(
    rf"\b(?:don'?t|do\s+not|never|without)\s+(?:use|search|browse|check|look\s+on)\s+{_WEB_SOURCE}\b"
    rf"|\bwithout\s+(?:actually\s+)?(?:using|searching|browsing|checking|looking\s+on)\s+{_WEB_SOURCE}\b"
    rf"|\b(?:not|instead\s+of|rather\s+than)\s+{_WEB_SOURCE}\b"
    r"|\b(?:my|our)\s+(?:notes?|files?|documents?|chat|messages?|e-?mails?)\s+only\b",
    re.IGNORECASE,
)
_CONDITIONAL_OR_NO_SEND = re.compile(
    r"\bonly\s+(?:if|after|once|when)\b"
    r"|\b(?:if|unless|until|after|once|when)\s+(?:i|we)\s+(?:approve|confirm|consent)\b"
    r"|\b(?:without\s+(?:sending|sharing|submitting|transmitting)|"
    r"(?:don'?t|do\s+not|never)\s+(?:send|share|submit|transmit))\s+"
    r"(?:(?:this|the|my|our|any)\s+(?:full\s+)?(?:message|query|prompt|text|request|data)\b"
    r"|[^.!?;\n]+\s+to\s+(?:(?:a|any|the)\s+)?search\s+engines?\b)"
    # Explicit local-only, approval, or no-external-send instructions veto the fallback.
    r"|\bkeep\s+(?:(?:the|this|that|my|our)\s+)?(?:query|search|request|prompt|message|it)\s+local\b"
    r"|\bkeep\s+(?:it|this|that)\s+local\b"
    r"|\bwait\s+for\s+(?:(?:my|our)\s+)?approval\b"
    r"|\b(?:don'?t|do\s+not|never)\s+(?:send|share|submit|transmit|search)\s+"
    r"(?:(?:anything|this|that|it|(?:the|this|my|our)\s+(?:query|message|request|prompt|data))\s+)?externally\b"
    r"|\bwithout\s+(?:sending|sharing|searching)\s+"
    r"(?:(?:anything|this|that|it|(?:the|this|my|our)\s+(?:query|message|request|prompt|data))\s+)?externally\b"
    # Close variants of the same local-only, approval, or no-send restrictions.
    r"|\b(?:don'?t|do\s+not|never)\s+(?:send|share|submit|transmit)\s+"
    r"(?:(?:anything|this|that|it|(?:the|this|my|our)\s+(?:query|message|request|prompt|data))\s+)?outside\b"
    r"|\bwithout\s+(?:sending|sharing|submitting|transmitting)\s+"
    r"(?:(?:anything|this|that|it|(?:the|this|my|our)\s+(?:query|message|request|prompt|data))\s+)?outside\b"
    r"|\bkeep\s+(?:everything|anything|it|this|that|(?:the|this|my|our)\s+(?:query|search|request|prompt|message|data))\s+on\s+(?:this|the)\s+device\b"
    r"|\bon\s+this\s+device\s+only\b"
    r"|\bask\s+(?:me|us)\s+(?:first|before)\b"
    r"|\bask\s+before\s+(?:you\s+)?(?:search|send|shar|go)"
    r"|\bstay\s+local\b"
    r"|\bkeep\s+everything\s+local\b"
    r"|\blocal(?:ly)?\s+only\b"
    r"|\b(?:don'?t|do\s+not|never)\s+go\s+online\b"
    r"|\boffline\s+only\b",
    re.IGNORECASE,
)

_ASK_TOPIC = "What would you like me to look up on the web?"
_ASK_PUBLIC_TOPIC = "What public topic would you like me to look up on the web?"
_SEARCH_UNAVAILABLE = "I couldn't run that web search."
_UNVERIFIED = "I couldn't verify an answer from the web results."


@dataclass(frozen=True)
class WebSearchQuery:
    topic: str = ""
    contains_credentials: bool = False


def web_lookup_restricted(user_text: str) -> bool:
    """True when the user ruled out the public web, or asked to keep the query local or wait."""
    unquoted = _unquoted_lookup(user_text)
    return bool(
        web_lookup_vetoed(user_text)
        or _private_target_on_router_failure(user_text)
        or _PRIVATE_OR_OFFLINE.search(unquoted)
        or _CONDITIONAL_OR_NO_SEND.search(unquoted)
    )


def required_web_search_query(route: TurnRoute, user_text: str) -> WebSearchQuery | None:
    """Return the topic or reason to ask for one when the fallback applies."""
    # Forwarded Telegram text and media captions are not the user's own request.
    if in_media_caption_turn():
        return None
    if (
        not flag_env_value("HEARTH_NB_EXPLICIT_WEB_SEARCH_ENABLED")
        or route.turn_intent != TurnIntent.WEB_RESEARCH
        or SEARCH_WEB_TOOL_NAME not in (route.tool_allowlist or ())
    ):
        return None
    if web_lookup_restricted(user_text):
        return None
    unquoted = _unquoted_lookup(user_text)
    request = _SEARCH_REQUEST.search(unquoted)
    if request is None:
        return None
    # Exact credentials can span punctuation or clauses removed from the topic.
    if redact_credentials(user_text) != user_text:
        return WebSearchQuery(contains_credentials=True)
    for group in ("before", "after", "tail"):
        start, end = request.span(group)
        if start != -1:
            # The match was on quote-masked text. Keep the user's actual topic spelling.
            topic = _TOPIC_END.split(user_text[start:end], maxsplit=1)[0].strip(" .,:")
            topic = _COURTESY.sub("", topic).rstrip(" ,")
            if topic and not _CONTEXT_REFERENCE.fullmatch(topic):
                return WebSearchQuery(topic)
    if request[0].startswith("?"):
        # A same-message question can supply the topic for a following "look it up".
        question = re.split(r"[.!?;\n]", user_text[:request.start()])[-1].strip()
        if question:
            return WebSearchQuery(question)
    return WebSearchQuery()


class ExplicitWebSearchRunner(AgentRunner):
    def __init__(self, query: WebSearchQuery, integrity_state: TurnIntegrityState) -> None:
        super().__init__()
        self._query = query
        self._integrity = integrity_state
        self._forced_search = False

    def _reply_from_forced_search(self) -> str:
        for record in reversed(self._integrity.tool_results):
            if record.name != SEARCH_WEB_TOOL_NAME:
                continue
            results, *pages = re.split(r"\n(?=Content from )", record.content or "")
            for page in pages:
                header = page.partition("\n")[0]
                url = header.removeprefix("Content from ").removesuffix(":")
                plain = page_plaintext_from_tool_payload(page)
                if url.startswith("https://") and plain:
                    _, excerpt = split_displayed_page(url, plain)
                    return grounded_fallback_from_page(excerpt)
            if results.startswith("Search results:\n") and (urls := _urls_from_search_body(results)):
                links = "\n".join(f"- {url}" for url in dict.fromkeys(urls))
                return f"{_UNVERIFIED}\n\nSearch results\n{links}"
            break
        return _UNVERIFIED

    async def _invoke_model(
        self, spec: AgentRunSpec, state: ModelRequestState, kwargs: dict[str, Any],
        *, record_timing: Callable[[LLMResponse], None] | None = None,
    ) -> LLMResponse:
        # Use only the evidence returned by the forced search. A second model
        # pass can repeat the unsupported draft even when the page contradicts it.
        if self._forced_search:
            return LLMResponse(self._reply_from_forced_search())
        response = await super()._invoke_model(spec, state, kwargs, record_timing=record_timing)
        if response.finish_reason in {"error", "refusal", "content_filter"}:
            return response
        if response.should_execute_tools and kwargs.get("tools"):
            return response
        if any(record.name in WEB_INTENT_TOOLS for record in self._integrity.tool_results):
            return response
        topic = self._query.topic
        if self._query.contains_credentials or redact_credentials(topic) != topic:
            return LLMResponse(_ASK_PUBLIC_TOPIC)
        if not topic:
            return LLMResponse(_ASK_TOPIC)
        if (
            not flag_env_value("HEARTH_WEB_RESEARCH_ENABLED")
            or not kwargs.get("tools")
            or SEARCH_WEB_TOOL_NAME not in spec.tools.tool_names
        ):
            return LLMResponse(_SEARCH_UNAVAILABLE)

        # Nanobot executes the registered tool through its normal integrity and
        # tracing hooks. The discarded draft never enters the transcript.
        self._forced_search = True
        return LLMResponse(
            content=None,
            tool_calls=[ToolCallRequest(uuid4().hex, SEARCH_WEB_TOOL_NAME, {"query": topic})],
            finish_reason="tool_calls",
            usage=response.usage,
        )
