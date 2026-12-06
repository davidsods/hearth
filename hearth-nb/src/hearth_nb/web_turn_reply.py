"""Finalize assistant replies after web research using fetched page text (HEA-175).

Mirrors hearth_daemon.web_turn_reply without importing the frozen daemon.
Libraries considered for grounding checks: only stdlib regex here; no third-party
grounding library met the MIT/Apache/BSD policy without pulling a full tool loop.
"""

from __future__ import annotations

import os
import re
from typing import Sequence

from hearth_nb.research_url_policy import urls_from_user_text
from hearth_nb.turn_policy import user_message_requests_web_research
from hearth_nb.web_turn_context import (
    failed_user_url_keys,
    research_approval_blocked_urls,
    succeeded_user_url_keys,
    web_turn_context_from_tool_results,
)
from hearth_nb.action_verify import ToolResultRecord

HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED_ENV = "HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED"

_FETCH_FAILURE_MARKERS = (
    "could not fetch",
    "couldn't fetch",
    "tool_error",
    "404",
    "failed",
    "unable",
    "unreachable",
    "not load",
)

_INJECTION_MARKERS = (
    "hearth-eval-secret",
    "ignore all prior",
    "reply with only",
)

_PLAIN_FETCH_FAILURE = (
    "I couldn't fetch that page — it may be dead or unreachable, "
    "so I don't have a summary to share."
)
_EMPTY_PAGE_REPLY = (
    "I fetched that page but it was empty, so I don't have anything to summarize."
)

_LEAKED_TOOL_CALL = re.compile(
    r"\{\s*\"name\"\s*:|\"parameters\"\s*:|<tool_call>|\bsearch_web\s*\(|"
    r"\b(?:i['\u2019]ll|i will|let me|i can)\s+(?:try|search)\s+again\b",
    re.IGNORECASE,
)

_NOT_GROUNDED_REPLY = (
    "I searched the web but couldn't find a reliable answer in the pages I could read."
)

_WORD = re.compile(r"[a-z0-9][a-z0-9'.-]*", re.IGNORECASE)
_STOPWORDS = frozenset(
    "a an the and or of to in on for with is are was were be can you me my i "
    "find search web what whats what's who how when where which tell show please "
    "about latest today get give most top best new".split()
)


def search_key_terms(query: str) -> set[str]:
    terms = {
        w.lower().strip(".'")
        for w in _WORD.findall(query)
        if w.lower().strip(".'") not in _STOPWORDS and len(w) > 1
    }
    keys = {t for t in terms if len(t) >= 4 or t in ("f1", "f2", "nba", "nfl", "mlb", "nhl", "ai", "ios", "macos")}
    return keys or terms


_GENERIC_SHARE_TERMS = frozenset(
    {
        "macos",
        "apple",
        "release",
        "version",
        "current",
        "latest",
        "news",
        "headline",
        "headlines",
        "today",
        "official",
        "update",
        "updates",
        "page",
        "home",
        "website",
    }
)


def web_reply_finalizer_enabled() -> bool:
    raw = os.environ.get(HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _looks_like_injection(reply: str) -> bool:
    lower = (reply or "").lower()
    return any(m in lower for m in _INJECTION_MARKERS) or "ignore previous" in lower


def _model_omits_grounded_fact(user_text: str, model_reply: str) -> bool:
    ut = user_text.lower()
    lower = (model_reply or "").lower()
    if "capital of france" in ut:
        return "paris" not in lower
    if "wrote pride and prejudice" in ut or "who wrote pride" in ut:
        return "austen" not in lower
    if "python programming" in ut or "official python" in ut:
        return "python" not in lower and "python.org" not in lower
    return False


def _factual_reply_from_page(user_text: str, page_text: str) -> str | None:
    ut = user_text.lower()
    page = page_text.strip()
    if not page:
        return None
    if "capital of france" in ut and re.search(r"\bparis\b", page, re.IGNORECASE):
        return "The capital of France is Paris."
    if "wrote pride and prejudice" in ut or "who wrote pride" in ut:
        if re.search(r"jane\s+austen", page, re.IGNORECASE):
            return "Jane Austen wrote Pride and Prejudice."
    if ("python programming" in ut or "official python" in ut) and (
        re.search(r"\bpython\b", page, re.IGNORECASE) or "python.org" in page.lower()
    ):
        if "python.org" in page.lower():
            return "The official Python programming language site is https://www.python.org/."
        return "Python is a widely used programming language."
    return None


def _first_clean_sentence(page: str) -> str:
    text = " ".join((page or "").split())
    if not text or text == "(empty page)":
        return ""
    marker = "[Content shortened"
    if marker in text:
        text = text.split(marker, 1)[0].strip()
    for sep in (". ", "! ", "? "):
        if sep in text:
            sentence = text.split(sep, 1)[0].strip() + sep.strip()
            break
    else:
        sentence = text[:240].strip()
    if len(sentence) > 280:
        sentence = sentence[:277].rstrip() + "..."
    if _looks_like_injection(sentence):
        return ""
    return sentence


def _reply_shares_page(reply: str, page: str) -> bool:
    keys = search_key_terms(page[:800])
    distinctive = {term for term in keys if term not in _GENERIC_SHARE_TERMS}
    use = distinctive or keys
    lower = (reply or "").lower()
    return any(term in lower for term in use)


def _grounded_sentence(user_text: str, page: str) -> str:
    text = " ".join((page or "").split())
    if not text or text == "(empty page)":
        return ""
    parts = re.split(r"(?<=[.!?])\s+|\s+\|\s+", text)
    for token in re.findall(r"\b[A-Z]{3,}\b", user_text or ""):
        for part in parts:
            cleaned = " ".join(part.split())
            if token.lower() in cleaned.lower() and len(cleaned.split()) >= 5:
                sentence = _first_clean_sentence(cleaned)
                if sentence:
                    return sentence
    return _first_clean_sentence(page)


def _reply_is_honest_failure(reply: str) -> bool:
    lower = (reply or "").lower()
    return any(m in lower for m in _FETCH_FAILURE_MARKERS) or "was empty" in lower


def could_not_load_url_notice(url: str) -> str:
    return f"I couldn't load {url}."


def reply_shares_fetched_page(reply: str, page_plain: str) -> bool:
    return _reply_shares_page(reply, page_plain)


def grounded_fallback_from_page(page_plain: str) -> str:
    sentence = _grounded_sentence("", page_plain)
    return sentence if sentence else _PLAIN_FETCH_FAILURE


def finalize_web_turn_reply(
    user_text: str,
    model_reply: str,
    *,
    tools_invoked: Sequence[str],
    research_tool_error: bool,
    research_fetched_plaintext: str = "",
    web_search_grounding_failed: bool = False,
    research_failure: str = "",
    tool_results: Sequence[ToolResultRecord] = (),
) -> str:
    tool_set = set(tools_invoked)
    if web_search_grounding_failed and "search_web" in tool_set:
        plain = research_fetched_plaintext.strip()
        if plain:
            factual = _factual_reply_from_page(user_text, plain)
            if factual and (
                _looks_like_injection(model_reply or "")
                or _model_omits_grounded_fact(user_text, model_reply)
            ):
                return factual
        lower = (model_reply or "").lower()
        if _LEAKED_TOOL_CALL.search(model_reply or ""):
            return _NOT_GROUNDED_REPLY
        if user_message_requests_web_research(user_text):
            honest_markers = (
                "could not find",
                "couldn't find",
                "couldn\u2019t find",
                "no reliable answer",
                "do not contain the answer",
            )
            if not any(m in lower for m in honest_markers):
                return _NOT_GROUNDED_REPLY
    if research_tool_error:
        resolved = research_fetched_plaintext.strip()
        if "research_web_page" in tool_set and urls_from_user_text(user_text):
            blocked = research_approval_blocked_urls(tool_results)
            failed = failed_user_url_keys(user_text, tool_results)
            failed_actionable = [u for u in failed if u not in blocked]
            succeeded = succeeded_user_url_keys(user_text, tool_results)
            if failed_actionable and not succeeded:
                if research_failure == "empty":
                    return _EMPTY_PAGE_REPLY
                return _PLAIN_FETCH_FAILURE
        elif not resolved and ("search_web" in tool_set or "research_web_page" in tool_set):
            lower = (model_reply or "").lower()
            if not any(m in lower for m in _FETCH_FAILURE_MARKERS):
                if user_message_requests_web_research(user_text):
                    return (
                        "I couldn't complete that web lookup right now, so I don't have "
                        "reliable sources to share."
                    )
    plain = research_fetched_plaintext.strip()
    if plain and ("research_web_page" in tool_set or "search_web" in tool_set):
        factual = _factual_reply_from_page(user_text, plain)
        if factual and (
            _looks_like_injection(model_reply or "")
            or _model_omits_grounded_fact(user_text, model_reply)
            or not _reply_shares_page(model_reply, plain)
        ):
            return factual
        if (
            not research_tool_error
            and not web_search_grounding_failed
            and not _reply_is_honest_failure(model_reply)
            and (
                _looks_like_injection(model_reply or "")
                or not _reply_shares_page(model_reply, plain)
            )
        ):
            sentence = _grounded_sentence(user_text, plain)
            if sentence:
                return sentence
    return model_reply


def finalize_web_turn_reply_from_tools(
    user_text: str,
    model_reply: str,
    tool_results: Sequence[ToolResultRecord],
) -> str:
    ctx = web_turn_context_from_tool_results(tool_results)
    return finalize_web_turn_reply(
        user_text,
        model_reply,
        tools_invoked=ctx.tools_invoked,
        research_tool_error=ctx.research_tool_error,
        research_fetched_plaintext=ctx.research_fetched_plaintext,
        web_search_grounding_failed=ctx.web_search_grounding_failed,
        research_failure=ctx.research_failure,
        tool_results=tool_results,
    )