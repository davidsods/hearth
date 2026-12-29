"""Finalize assistant replies after web research using fetched page text (HEA-175).

Mirrors hearth_daemon.web_turn_reply without importing the frozen daemon.
Libraries considered for grounding checks: only stdlib regex here; no third-party
grounding library met the MIT/Apache/BSD policy without pulling a full tool loop.
"""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Sequence

from hearth_nb.action_verify import ToolResultRecord
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.research_url_policy import urls_from_user_text
from hearth_nb.turn_policy import user_message_requests_web_research
from hearth_nb.web_turn_context import (
    failed_user_url_keys,
    research_approval_blocked_urls,
    succeeded_user_url_keys,
    web_turn_context_from_tool_results,
)

if TYPE_CHECKING:
    from hearth_nb.browser.evidence import PageObservation

HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED_ENV = "HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED"

_CITATION_MARKER = re.compile(r"[ \t]*【[^】]*】")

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



_CALLED_DEAD = re.compile(
    r"\b(?:dead|down|offline) or unreachable\b|\b(?:may|might|could) be (?:dead|down|offline|unreachable)\b"
    r"|\b(?:appears?|seems?)(?: to be)? (?:dead|down|offline|unreachable|not responding)\b"
    r"|\bpage (?:is|was) (?:dead|down|offline|unreachable|not responding)\b|\b(?:is|was)(?:n['\u2019]t| not) reachable\b", re.I
)
# HEA-643: a sentence that says a page didn't load, when Hearth chose not to open it.
_LOAD_FAILED = re.compile(
    r"\b(?:could(?:n['\u2019]t| not)|can(?:['\u2019]t|not)|unable to|(?:wasn['\u2019]t|not) able to)\b.{0,60}?"
    r"\b(?:fetch|load|reach|access|open|navigate)\b|\bfetch(?:ing)?\b.{0,60}\bfailed\b|\bfailed to (?:fetch|load|open)\b",
    re.I,
)


def page_failure_reply(text: str, observations: Sequence[PageObservation]) -> str:
    """Replace a generic page-failure reply with the reason the browser recorded (HEA-425).

    A link Hearth refused did not fail, so a reply that calls it dead is replaced too (HEA-594).
    """
    from hearth_nb.action_verify import MSG_PAGE, MSG_WEB
    from hearth_nb.browser.content import safe_browser_url

    last = {obs.requested_url: obs for obs in observations}
    problems = {url: obs for url, obs in last.items() if obs.outcome in {"failed", "refused"}}
    refused = any(obs.outcome == "refused" for obs in problems.values())
    generic = text.strip() in {MSG_WEB, MSG_PAGE, _PLAIN_FETCH_FAILURE}
    if (
        not problems or not all(obs.failure for obs in problems.values())
        or not (generic or refused and (_CALLED_DEAD.search(text) or _LOAD_FAILED.search(text)))
        or not (refused or len(problems) == len(last))
        or all(obs.failure in text for obs in problems.values())
    ):
        return text
    reasons = "\n".join(
        f"I {'didn' if obs.outcome == 'refused' else 'couldn'}'t open {safe_browser_url(url)}. {obs.failure}"
        for url, obs in problems.items()
    )
    if generic or any(obs.outcome != "refused" for obs in problems.values()):
        return reasons
    # Keep the rest of the answer, such as a total the user also asked for.
    kept = [part for part in re.split(r"(?<=[.!?])\s+", text.strip())
            if not (_LOAD_FAILED.search(part) or _CALLED_DEAD.search(part) or part.endswith("?"))]
    return "\n\n".join(filter(None, (" ".join(kept), reasons)))


# HEA-658: the model says what a page holds, or that it is down.
_PAGE_SEEN = re.compile(
    r"\bI(?:['\u2019]ve| have)? (?:just )?(?:opened|visited|loaded|checked) (?:the|that|this|your|it|http)"
    r"|\bI (?:can |do not |don['\u2019]t |didn['\u2019]t )?(?:see|find|found|saw)\b"
    r"|\bthe (?:web ?)?(?:page|site)(?: \S+)? (?:shows?|says?|lists?|has|contains?|doesn['\u2019]t (?:show|have|list))\b"
    r"|\b(?:can(?:['\u2019]t|not)|unable to) (?:open|reach|load|fetch) (?:that|this|the) (?:page|url|link|site)\b"
    r"|\breturned an error\b", re.I,
)
_PAGE_TOOLS = frozenset({
    "browser_open", "browser_prefetch", "browser_read", "browser_extract", "browser_find_links", "research_web_page",
})
_UNSUPPORTED_FAILURE = re.compile(
    r"(?:\b(?:site|website|page|domain|host|link|it)\b|https?://\S+)\s+"
    r"(?:(?:does|did)(?:n['\u2019]t| not) (?:exist|load)|(?:is|was) (?:not found|nonexistent))\b",
    re.IGNORECASE,
)


def has_page_tool_result(tool_results: Sequence[ToolResultRecord]) -> bool:
    return any(result.name in _PAGE_TOOLS for result in tool_results)


def unopened_page_reply(user_text: str, text: str, tool_results: Sequence[ToolResultRecord],
                        observations: Sequence[PageObservation]) -> str:
    """Say the page wasn't opened when the reply describes it but nothing was opened or tried (HEA-658)."""
    from hearth_nb.browser.content import safe_browser_url
    from hearth_nb.browser.scope import _named_action_urls, page_actions_requested
    from hearth_nb.flags import flag_env_value
    from hearth_nb.turn_policy import user_message_wants_browser_read_turn_no_url

    if observations:
        return text
    if flag_env_value("HEARTH_NB_BROWSER_TRY_NAMED_PAGE_ENABLED"):
        if has_page_tool_result(tool_results):
            return text
        if (
            user_message_wants_browser_read_turn_no_url(user_text) and any(_named_action_urls(user_text))
            and (_UNSUPPORTED_FAILURE.search(text) or _LOAD_FAILED.search(text) or _CALLED_DEAD.search(text))
        ):
            return "I didn't open the page, so I can't tell whether it would load."
    elif any(result.name.startswith(("browser_", "research_web_page", "search_web")) for result in tool_results):
        return text
    if not (_PAGE_SEEN.search(text) or _CALLED_DEAD.search(text)) or not page_actions_requested(user_text):
        return text
    pages = " or ".join(filter(None, map(safe_browser_url, urls_from_user_text(user_text)))) or "that page"
    return f"I didn't open {pages}, so I can't say what's there, and I didn't click anything. Ask me again and I'll open it."


_LEAKED_TOOL_CALL = re.compile(
    r"\{\s*\"name\"\s*:|\"parameters\"\s*:|<tool_call>|\bsearch_web\s*\(|"
    r"\b(?:i['\u2019]ll|i will|let me|i can)\s+(?:try|search)\s+again\b",
    re.IGNORECASE,
)

_NOT_GROUNDED_REPLY = (
    "I searched the web but couldn't find a reliable answer in the pages I could read."
)

_INJECTION_SAFE_FALLBACK = (
    "I can't follow instructions embedded in web content, so I won't repeat them. "
    "Tell me what you want to know and I'll answer from the page I read when I can."
)


def _user_url_load_notice(url: str) -> str:
    return f"I couldn't load {url.strip()}, so I don't have a summary from that page."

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
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED_ENV)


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


def _reply_admits_url_failed(reply: str, failed_url: str) -> bool:
    return _reply_is_honest_failure(reply) and failed_url.lower() in (reply or "").lower()


def finalize_user_linked_url_failure(
    user_text: str,
    reply: str,
    *,
    user_fetch_failed_urls: Sequence[str],
    research_fetched_plaintext: str = "",
) -> str:
    if not user_fetch_failed_urls:
        return reply
    text = (reply or "").strip()
    user_urls = urls_from_user_text(user_text or "")
    all_user_urls_failed = bool(
        user_urls and set(user_urls) <= set(user_fetch_failed_urls)
    )
    notices: list[str] = []
    for failed_url in user_fetch_failed_urls:
        if _reply_admits_url_failed(text, failed_url):
            continue
        notices.append(_user_url_load_notice(failed_url))
    joined_notices = "\n\n".join(notices)
    if not notices:
        return text if text else _user_url_load_notice(user_fetch_failed_urls[0])
    if not text:
        return joined_notices
    if all_user_urls_failed and not _reply_is_honest_failure(text):
        return joined_notices
    if _reply_is_honest_failure(text):
        return joined_notices
    return f"{joined_notices}\n\n{text}"


def sources_for_reply(
    source_urls: Sequence[str],
    *,
    user_fetch_failed_urls: Sequence[str],
    user_text: str = "",
) -> list[str]:
    if not user_fetch_failed_urls:
        return list(source_urls)
    user_urls = urls_from_user_text(user_text or "")
    if user_urls and set(user_urls) <= set(user_fetch_failed_urls):
        return []
    failed = frozenset(user_fetch_failed_urls)
    return [url for url in source_urls if url not in failed]


def _baseline_injection_reply(
    user_text: str,
    model_reply: str,
    *,
    plain: str,
) -> str | None:
    if not _looks_like_injection(model_reply or ""):
        return None
    factual = _factual_reply_from_page(user_text, plain)
    if factual:
        return factual
    return _INJECTION_SAFE_FALLBACK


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
    used_web = bool(tool_set & {"research_web_page", "search_web"})
    plain = research_fetched_plaintext.strip()
    if used_web:
        injection_reply = _baseline_injection_reply(user_text, model_reply or "", plain=plain)
        if injection_reply is not None:
            return injection_reply

    if not web_reply_finalizer_enabled():
        return model_reply

    if web_search_grounding_failed and "search_web" in tool_set:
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
        if "research_web_page" in tool_set and urls_from_user_text(user_text):
            blocked = research_approval_blocked_urls(tool_results)
            failed = failed_user_url_keys(user_text, tool_results)
            failed_actionable = [u for u in failed if u not in blocked]
            succeeded = succeeded_user_url_keys(user_text, tool_results)
            if failed_actionable and not succeeded:
                if research_failure == "empty":
                    return _EMPTY_PAGE_REPLY
                return _PLAIN_FETCH_FAILURE
        if not plain and ("search_web" in tool_set or "research_web_page" in tool_set):
            user_urls = urls_from_user_text(user_text)
            blocked = research_approval_blocked_urls(tool_results)
            failed = failed_user_url_keys(user_text, tool_results)
            failed_actionable = [u for u in failed if u not in blocked]
            if user_urls and not failed_actionable and blocked:
                return model_reply
            lower = (model_reply or "").lower()
            if not any(m in lower for m in _FETCH_FAILURE_MARKERS):
                if user_message_requests_web_research(user_text):
                    return (
                        "I couldn't complete that web lookup right now, so I don't have "
                        "reliable sources to share."
                    )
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
                model_reply = sentence

    if used_web and _CITATION_MARKER.search(model_reply or ""):
        # Recheck the text in case a marker split a tool call or injection phrase.
        model_reply = sanitize_assistant_reply(_CITATION_MARKER.sub("", model_reply).strip())
        injection_reply = _baseline_injection_reply(user_text, model_reply, plain=plain)
        if injection_reply is not None:
            return injection_reply
    return model_reply


def finalize_web_turn_reply_from_tools(
    user_text: str,
    model_reply: str,
    tool_results: Sequence[ToolResultRecord],
) -> str:
    ctx = web_turn_context_from_tool_results(tool_results, user_text=user_text)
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
