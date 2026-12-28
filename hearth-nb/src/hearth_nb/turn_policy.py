"""Turn-level tool gating for small local models (model always runs)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from typing import TYPE_CHECKING

from hearth_nb.tool_prepare import ToolProfile

if TYPE_CHECKING:
    from hearth_nb.intent_router import TurnIntent
_EXACT_REPLY = re.compile(
    r"^\s*reply\s+with\s+exactly\s*:\s*(.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_MODEL_IDENTITY = re.compile(
    r"^\s*(?:"
    r"(?:what|which)\s+model(?:\s+are\s+you(?:\s+running)?)?"
    r"|who\s+are\s+you"
    r"|what\s+are\s+you(?:\s+running\s+on)?"
    r")\s*\??\s*$",
    re.IGNORECASE,
)
_GREETING_ONLY = re.compile(
    r"^\s*(?:hi|hello|hey|good\s+(?:morning|afternoon|evening)|thanks|thank\s+you)[!.?\s]*$",
    re.IGNORECASE,
)

# User must explicitly ask for web lookup — not for identity, exact text, or chit-chat.
_PREFERENCE_SAVE_CUES = (
    "don't forget",
    "dont forget",
    "do not forget",
    "my preference",
    "save preference",
    "i prefer",
    "call me ",
    "preferred name",
)
_REMEMBER_SAVE_REQUEST = re.compile(
    r"(?:\bplease\s+remember\b|\bremember\s+(?:that|my|this|the|to)\b)",
    re.IGNORECASE,
)
_REMEMBER_RECALL_OR_ASSERTION = re.compile(
    r"\b(?:do\s+you\s+remember|i\s+remember|i['']ll\s+remember|i\s+will\s+remember)\b",
    re.IGNORECASE,
)

_WEB_RESEARCH_CUES = (
    "look up",
    "look on the web",
    "search the web",
    "search online",
    "use the web",
    "using the web",
    "from the web",
    "on the web",
    "on the internet",
    "check the web",
    "on the web for",
    "google ",
    "fetch ",
    "http://",
    "https://",
    "web page",
    "website",
    "browse ",
    "open url",
)


RESEARCH_WEB_PAGE_DENIED = (
    "TOOL_ERROR: research_web_page is only for explicit web lookup requests. "
    "Answer from your Runtime/identity instructions or ask the user to clarify."
)


@dataclass(frozen=True)
class TurnRoute:
    """Per-turn model settings (Ollama always runs)."""

    tool_profile: ToolProfile = "all"
    """Which function tools may be advertised to the model this turn."""

    omit_model_history: bool = False
    """When True, prior thread rows are not replayed (exact/identity/greeting/factual)."""

    tool_allowlist: frozenset[str] | None = None
    """When set, only these tool names may be offered (after stub/profile filters)."""

    turn_intent: TurnIntent | None = None
    """Classified intent for logging (HEA-47) and local traces (HEA-77)."""

    @property
    def disable_tools(self) -> bool:
        """Legacy flag: no tools on the wire for this turn."""
        return self.tool_profile == "none"


def research_web_page_denied(user_turn_text: str) -> str | None:
    """Return the TOOL_ERROR body when web fetch is not allowed for this user message."""
    if user_turn_text.strip() and not user_message_requests_web_research(user_turn_text):
        return RESEARCH_WEB_PAGE_DENIED
    return None


def user_message_is_standalone(text: str) -> bool:
    """Exact reply, identity, and greeting turns stay free of document context."""
    stripped = text.strip()
    if not stripped:
        return False
    return bool(
        _EXACT_REPLY.match(stripped)
        or _MODEL_IDENTITY.match(stripped)
        or _GREETING_ONLY.match(stripped)
    )


def route_turn(user_text: str) -> TurnRoute:
    """Choose tool gating for this inbound message (never skips the model)."""
    from hearth_nb.intent_router import route_from_intent

    return route_from_intent(user_text)


def user_message_requests_preference_list(text: str) -> bool:
    """True when the user asked to read back stored preferences (not save)."""
    lowered = text.lower()
    if user_message_requests_preference_save(text):
        return False
    list_cues = (
        "list my saved preferences",
        "list my preferences",
        "list preferences",
        "what preferences",
        "preferences do you have",
        "saved preferences",
        "show my preferences",
        "preferences you have",
    )
    return any(cue in lowered for cue in list_cues)


def user_message_contains_https_url(text: str) -> bool:
    """True when the user message embeds at least one https/http URL."""
    from hearth_nb.research_url_policy import urls_from_user_text

    return bool(urls_from_user_text(text))


def user_message_explicit_url_fetch_only(text: str) -> bool:
    """True when routing should offer research_web_page (URL in message)."""
    return user_message_contains_https_url(text)


_PAGE_LINKS_REQUEST = re.compile(
    r"(?:please\s+|can\s+you\s+(?:please\s+)?)?"
    r"(?:"
    r"(?:list|show(?:\s+me)?)\s+(?:all\s+)?the\s+links"
    r"(?:\s+on\s+(?:this|the)\s+page)?"
    r"|(?:(?:what|which)\s+links\s+are|what\s+are\s+the\s+links)"
    r"\s+on\s+(?:this|the|that)\s+page"
    r")\s*[?.!]?",
    re.IGNORECASE,
)


# HEA-282: a browser-cued request that also asks for the page's links ("Open X in your
# browser and list the links") is a browser read, not a named-list read.
_BROWSER_PAGE_LINKS_CLAUSE = re.compile(
    r"\b(?:"
    r"(?:list|show(?:\s+me)?)\s+(?:all\s+)?(?:the\s+|its\s+)?links"
    r"|(?:what|which)\s+links\s+(?:are\s+)?(?:on|in)\b"
    r"|what\s+are\s+the\s+links"
    r")",
    re.IGNORECASE,
)
# Quoted text ("Remove 'open the site and list the links' from my work list") and list
# edits are not requests to read page links.
_QUOTED_SPAN = re.compile(r"'[^']*'|\"[^\"]*\"|\u201c[^\u201d]*\u201d|\u2018[^\u2019]*\u2019")
_LIST_EDIT_REQUEST = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:add|remove|delete|put|take|cross|check\s+off)\b"
    r".*\b(?:list|todo|to-do)\b",
    re.IGNORECASE | re.DOTALL,
)
_PAGE_LINKS_NEGATION = re.compile(
    r"\b(?:don['\u2019]?t|do\s+not|never|without|no\s+need\s+to)\s+(?:list|show)\b",
    re.IGNORECASE,
)


def user_message_asks_page_links(text: str) -> bool:
    """Recognize standalone requests to list links on an open page.

    Also true for an explicit browser-read request that asks for the page links.
    """
    stripped = (text or "").strip()
    if _PAGE_LINKS_REQUEST.fullmatch(stripped) is not None:
        return True
    unquoted = _QUOTED_SPAN.sub(" ", stripped)
    return (
        bool(_BROWSER_PAGE_LINKS_CLAUSE.search(unquoted))
        and not url_prefetch_vetoed(stripped)
        and not _LIST_EDIT_REQUEST.search(stripped)
        and not _PAGE_LINKS_NEGATION.search(stripped)
        and not _BROWSER_READ_NEGATION.search(stripped)
        and user_message_wants_browser_read_turn_no_url(unquoted)
    )


_BROWSER_TARGET_END = (
    r"\b(?!(?:['\u2019]s|\s+(?:settings?|source|map|shortener|preferences|options|out)\b))"
)
_BROWSER_READ_TURN = re.compile(
    r"\b(?:"
    r"open\s+(?:this|that|the)\s+(?:page|site|url)" + _BROWSER_TARGET_END +
    r"|read\s+(?:this|that|the)\s+site" + _BROWSER_TARGET_END +
    r"|read-only\s+browser"
    r"|(?:^|[,;:]\s*|\b(?:please|can\s+you|could\s+you|would\s+you|hey)[ \t]+)"
    r"(?:please[ \t]+)?(?:open|go[ \t]+to|browse[ \t]+to|visit|load|pull[ \t]+up)\b"
    r"(?:[ \t]+(?!(?:and|then)\b)[^\s,;!'\"“”]+){1,6}"
    r"[ \t]+in[ \t]+(?:your|my|the)[ \t]+(?:web[ \t]+)?browser\b"
    r"|(?:^|[.!?]\s+)(?:please[ \t]+)?in[ \t]+(?:your|my|the)[ \t]+(?:web[ \t]+)?browser\b(?:[ \t]*[,:][ \t]*|[ \t]+)"
    r"(?:please[ \t]+)?(?:open|go[ \t]+to|browse[ \t]+to|visit|load|read|check)\b"
    r"|(?:browser_open|browser_read|browser_find_links|browser_extract)\b"
    r")",
    re.IGNORECASE,
)
_BROWSER_USE_CUE = re.compile(
    r"\b(?:use|using|via|with)\s+(?:your|my|the)\s+(?:web\s+)?browser\b"
    r"(?!\s+(?:history|settings|extensions?|tabs?|cache|cookies|bookmarks?|downloads?|data|window|preferences)\b)"
    r"(?!['\u2019]s\b)",
    re.IGNORECASE,
)
_BROWSER_USE_SUFFIX = re.compile(
    r"\s*:|\s+(?:to|for|and|open|read|go|visit|find|browse|check|search|look|tell)\b",
    re.IGNORECASE,
)
_BROWSER_READ_VERB = re.compile(r"\b(?:open|read|go|visit|find|browse)\b", re.IGNORECASE)
_BROWSER_READ_NEGATION = re.compile(
    r"\b(?:(?:not|never|don['’]t)\s+(?:use|using)"
    r"|(?:without|avoid|avoiding|skip|rather than|instead of|no)(?:\s+(?:use|using))?)"
    r"\s+(?:(?:your|my|the|a)\s+)?(?:web\s+)?browser\b",
    re.IGNORECASE,
)


def user_message_wants_browser_read_turn_no_url(text: str) -> bool:
    """True for open-page / explicit browser-tool phrasing, or a command to act on a given address."""
    stripped = (text or "").strip()
    if not stripped or _BROWSER_READ_NEGATION.search(stripped):
        return False
    from hearth_nb.browser.scope import browser_form_request, page_actions_requested
    if _BROWSER_READ_TURN.search(stripped) or browser_form_request(stripped) or page_actions_requested(stripped):
        return True
    cue = _BROWSER_USE_CUE.search(stripped)
    return cue is not None and (
        _BROWSER_USE_SUFFIX.match(stripped, cue.end()) is not None
        or _BROWSER_READ_VERB.search(stripped) is not None
        or user_message_contains_https_url(stripped)
    )


def user_message_wants_browser_read_turn(text: str) -> bool:
    """True for explicit browser cues and standalone page-link requests.

    Bare https URLs still use research_web_page so dead-link and prefetch paths stay honest.
    """
    return user_message_asks_page_links(text) or user_message_wants_browser_read_turn_no_url(text)


# "What is my favorite color?" / "What's my preferred name?"
_PREFERENCE_RECALL = re.compile(
    r"^\s*what(?:'s| is|s)\s+my\s+([a-z0-9][a-z0-9 _-]{0,80}?)\s*\??\s*$",
    re.IGNORECASE,
)
# Common paraphrases that should not depend on the model guessing.
_PREFERENCE_RECALL_PARAPHRASE = re.compile(
    r"^\s*(?:"
    r"tell\s+me\s+my\s+([a-z0-9][a-z0-9 _-]{0,80}?)"
    r"|(?:do\s+you\s+know|remind\s+me(?:\s+what)?)\s+my\s+([a-z0-9][a-z0-9 _-]{0,80}?)"
    r"(?:\s+is)?"
    r")\s*\??\s*$",
    re.IGNORECASE,
)


def _recall_phrase_from_match(match: re.Match[str]) -> str | None:
    phrase = next((g for g in match.groups() if g), None)
    if phrase is None:
        return None
    phrase = phrase.strip().strip(".").strip()
    return phrase or None


def preference_recall_key(text: str) -> str | None:
    """Preference key for a 'what is my <fact>?' question, or None."""
    stripped = text.strip()
    match = _PREFERENCE_RECALL.match(stripped)
    if match is None:
        match = _PREFERENCE_RECALL_PARAPHRASE.match(stripped)
    if match is None:
        return None
    phrase = _recall_phrase_from_match(match)
    if phrase is None:
        return None
    if not phrase:
        return None
    key = phrase.lower().replace(" ", "_").replace("-", "_")
    key = re.sub(r"_+", "_", key).strip("_")
    if not key or not re.fullmatch(r"[a-z0-9_]+", key):
        return None
    return key


def user_message_requests_preference_recall(text: str) -> bool:
    """True when the user is asking for one stored preference by name."""
    return preference_recall_key(text) is not None


def user_message_requests_preference_save(text: str) -> bool:
    """True when the user asked to remember or set a durable preference."""
    stripped = text.strip()
    if not stripped:
        return False
    lowered = stripped.lower()
    if _REMEMBER_RECALL_OR_ASSERTION.search(lowered):
        return False
    if _REMEMBER_SAVE_REQUEST.search(stripped):
        return True
    return any(cue in lowered for cue in _PREFERENCE_SAVE_CUES)


def user_message_preference_incomplete(text: str) -> bool:
    """True when a remember request is missing the value (e.g. ends with 'favorite_color is')."""
    if not user_message_requests_preference_save(text):
        return False
    stripped = text.strip()
    if re.search(r"(?:^|:)\s*[a-z0-9_ ]+\s+is\s*\.?\s*$", stripped, re.IGNORECASE):
        return True
    if re.search(r"\bremember\b.*\bis\s*\.?\s*$", stripped, re.IGNORECASE):
        return True
    return False


def user_message_is_exact_reply_instruction(text: str) -> bool:
    """True when the user message is a strict exact-reply instruction."""
    return bool(_EXACT_REPLY.match(text.strip()))


def user_message_is_greeting_only(text: str) -> bool:
    """True for standalone hi/hello/hey/thanks turns (no task payload)."""
    return bool(_GREETING_ONLY.match(text.strip()))


def _has_web_cue(lowered: str, cue: str) -> bool:
    """Substring cue match that ignores hits inside a longer word ("research online")."""
    start = lowered.find(cue)
    while start != -1:
        if start == 0 or not lowered[start - 1].isalpha():
            return True
        start = lowered.find(cue, start + 1)
    return False


def user_message_requests_web_research(text: str) -> bool:
    """True when the user asked to fetch or search the web, explicitly or implicitly.

    Explicit: "search the web", "look up", a URL. Implicit (PIP-54): a search/find verb
    aimed at something outside this Mac ("can you find the bears game score") or a question
    that needs current information (news, scores, weather, prices). Implicit cues never
    fire for local file/folder requests or Mail/Calendar/Reminders stubs.
    """
    lowered = text.lower()
    if "google.com" in lowered or "www." in lowered:
        return True
    if any(_has_web_cue(lowered, cue) for cue in _WEB_RESEARCH_CUES):
        return True
    return user_message_implies_web_research(text)


# Search/find verbs that point at the outside world (not "find my file").
_IMPLICIT_WEB_SEARCH_VERB = re.compile(
    r"\b(?:"
    r"search\s+for"
    r"|google"
    r"|look\s+(?:for|into)"
    r"|find\s+out"
    r"|find\s+(?:me\s+)?(?:the|a|an|some|any|info|information|details|news|latest|current"
    r"|today'?s|tonight'?s|yesterday'?s|who|what|when|where|how|which|reviews?|prices?)\b"
    r"|check\s+(?:the\s+)?(?:news|score|scores|weather|forecast|price|prices|headlines)"
    r")",
    re.IGNORECASE,
)

# Questions that need fresh, real-world information a local model cannot know.
_IMPLICIT_WEB_FRESHNESS = re.compile(
    r"\b(?:"
    r"latest|news|headlines?|breaking"
    r"|scores?|standings|box\s+score|who\s+won|won\s+(?:the|last)"
    r"|weather|forecast"
    r"|stock\s+price|share\s+price|price\s+of|exchange\s+rate|bitcoin\s+price"
    r"|trending|release\s+date|box\s+office|election\s+results?"
    r"|current\s+(?:events|price|status|ceo|president|prime\s+minister)"
    r")\b",
    re.IGNORECASE,
)

_LOCAL_TARGET = re.compile(r"\b(?:files?|folders?|documents?|spotlight|my\s+mac)\b", re.IGNORECASE)

# A direct request can start the message or follow a complete question or sentence.
_LOOK_UP_REQUEST = re.compile(
    r"(?:^|[.!?]\s*)(?:(?:i(?:'d|\s+would)\s+(?:like|love)|i\s+(?:want|need))\s+you\s+to\s+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
    r"look\s+(?:it|that|this|them)\s+up\b",
    re.IGNORECASE,
)
_LOOK_UP_NON_REQUEST_SUFFIX = re.compile(
    r"\s*(?:[,:–—-]\s*)?(?:and\s+down|over|himself|herself|themselves|yourself|myself|itself"
    r"|mean(?:s|ing)?)\b",
    re.IGNORECASE,
)
_LOOK_UP_NEGATION = re.compile(
    r"\b(?:don'?t|do\s+not|never|no\s+need\s+to|stop|won't|can't|cannot|shouldn't)\b",
    re.IGNORECASE,
)
_LOOK_UP_PRIVATE_TARGET = re.compile(
    r"\b(?:notes?|e-?mails?|mail|calendars?|reminders?|messages?|texts?|contacts?"
    r"|saved|preferences?|lists?|(?:in|on|from|through)\s+my"
    r"|my\s+(?:[\w-]+\s+){0,3}(?:drive|desktop|downloads?|inbox|archive|storage))\b",
    re.IGNORECASE,
)
_LOOK_UP_QUOTED_SPAN = re.compile(
    r'''"[^"]*(?:"|$)|(?<!\w)'(?:[^']|'(?=\w))*(?:'|$)'''
    r"|\x60+[^\x60]*(?:\x60+|$)|«[^»]*(?:»|$)"
)
_LOOKUP_CLAUSE_BREAK = re.compile(r"[.;!?\n]|,\s+but\s+", re.IGNORECASE)
_LOOKUP_COMPLEMENT = r"\s+(?:(?:it|that|this|them)\s+up|up|for|into)"
_LOOKUP_ACTION = rf"(?:look{_LOOKUP_COMPLEMENT}|search|google|browse\s+the\s+web)\b"
_LOOKUP_GERUND = rf"(?:looking{_LOOKUP_COMPLEMENT}|searching|googling|browsing\s+the\s+web)\b"
_LOOKUP_CANCEL = re.compile(
    rf"^(?:(?:please|just|actually|and|so|but|you),?\s+)*"
    rf"(?:(?:don'?t|do\s+not)\s+(?:need|have)\s+to|don'?t|do\s+not|never(?:\s+mind)?|no\s+need\s+to|stop)\s+"
    rf"(?:(?:even|actually|just|really|bother\s+to)\s+)*(?:{_LOOKUP_ACTION}|{_LOOKUP_GERUND})",
    re.IGNORECASE,
)
_LOOKUP_BARE_CANCEL = re.compile(r"(?:actually,?\s+)?never\s+mind", re.IGNORECASE)
_LOOKUP_AFFIRM = re.compile(
    rf"(?:(?:actually|instead),?\s+)?(?:(?:i(?:'d|\s+would)\s+(?:like|love)|i\s+(?:want|need))\s+you\s+to\s+)?(?:(?:can|could|would|will)\s+you\s+)?"
    rf"(?:please\s+)?(?P<action>{_LOOKUP_ACTION})",
    re.IGNORECASE,
)


def _mask_lookup_quotes(normalized: str) -> str:
    # Mask quotes without creating sentence boundaries or shifting the match offsets.
    return _LOOK_UP_QUOTED_SPAN.sub(lambda span: "#" * len(span[0]), normalized)


def _is_direct_look_up_request(text: str) -> bool:
    """Recognize a pronoun lookup addressed to the assistant."""
    from hearth_nb.reply_sanitize import fold_typographic_quotes

    if _LOOK_UP_PRIVATE_TARGET.search(text):
        return False
    normalized = fold_typographic_quotes(text)
    request = _LOOK_UP_REQUEST.search(_mask_lookup_quotes(normalized))
    if request is None or _LOOK_UP_NEGATION.search(normalized, 0, request.start()):
        return False
    return _LOOK_UP_NON_REQUEST_SUFFIX.match(normalized, request.end()) is None


def web_lookup_override(text: str) -> bool | None:
    """Return an explicit lookup decision, or None to use the usual routing cues."""
    from hearth_nb.reply_sanitize import fold_typographic_quotes

    unquoted = _mask_lookup_quotes(fold_typographic_quotes(text))
    override = None
    for clause in _LOOKUP_CLAUSE_BREAK.split(unquoted):
        clause = clause.strip()
        # A bare cancellation only applies after this message explicitly requested lookup.
        if _LOOKUP_CANCEL.match(clause) or (
            override is True and _LOOKUP_BARE_CANCEL.fullmatch(clause)
        ):
            override = False
            continue
        request = _LOOKUP_AFFIRM.match(clause)
        if request and _LOOK_UP_NON_REQUEST_SUFFIX.match(clause, request.end()):
            continue
        clause = clause[request.start("action"):] if request else clause
        direct = _LOOK_UP_REQUEST.match(clause)
        if direct and re.match(r"\s+on\s+the\s+(?:web|internet)\b", clause[direct.end():], re.IGNORECASE):
            override = True
        elif direct and _LOOK_UP_PRIVATE_TARGET.search(text):
            continue
        elif override is False:
            if user_message_requests_web_research(clause):
                override = True
        elif direct and _LOOK_UP_NEGATION.search(unquoted) and not (
            _looks_like_file_request(text)
            or _LOCAL_TARGET.search(text)
            or user_message_requests_preference_save(text)
        ):
            override = True
    return override


def web_lookup_vetoed(text: str) -> bool:
    """Whether a model web classification would override a lookup veto."""
    from hearth_nb.reply_sanitize import fold_typographic_quotes

    if web_lookup_override(text) is False:
        return True
    unquoted = _mask_lookup_quotes(fold_typographic_quotes(text))
    start = 0
    for boundary in _LOOKUP_CLAUSE_BREAK.finditer(unquoted + "\n"):
        end = boundary.start()
        clause = unquoted[start:end].lstrip()
        request = _LOOK_UP_REQUEST.match(clause)
        if request and _LOOK_UP_NON_REQUEST_SUFFIX.match(clause, request.end()) is None:
            # Match origin/main's whole-message private-source veto.
            if _LOOK_UP_PRIVATE_TARGET.search(text):
                return True
        start = boundary.end()
    return False


# HEA-372: URL prefetch shares main's text-routing lookup veto; URL-open cancellations stay sticky.
_WIKI_SOURCE_URL = re.compile(
    r"\b(?:in|on|from)\s+(?:my|our)\s+wiki\s*:\s*[\"'<(\[]?\s*<?https?://", re.IGNORECASE
)
_PRIVATE_SOURCE_CUE = re.compile(
    r"\b(?:my|our|saved|in|on|from|through)\s+(?:\w+\s+){0,2}$", re.IGNORECASE
)
_URL_OPEN_CANCEL = re.compile(
    r"(?:^|[.!?;,\n]\s*|\bbut\s+)"
    r"(?:(?:please|just|actually|and|so|but|you),?\s+)*"
    r"(?:(?:you\s+)?(?:don'?t|do\s+not)\s+(?:need|have)\s+to|don'?t|do\s+not|no\s+need\s+to|never)\s+"
    r"(?:(?:even|actually|just|really|bother\s+to)\s+)*"
    r"(?:open|fetch|visit|load)(?:ing)?\s+(?:on\s+)?"
    r"(?:[\"'<]?<?https?://|[\"']?(?:it|that|them|(?:the|that)\s+(?:link|url|page|article|site|website))\b"
    r"(?!\s+(?:yourself|myself)\b))",
    re.IGNORECASE,
)


def _lookup_cancel_clause(text: str) -> bool:
    from hearth_nb.reply_sanitize import fold_typographic_quotes

    unquoted = _mask_lookup_quotes(fold_typographic_quotes(text))
    return any(_LOOKUP_CANCEL.match(c.strip()) for c in _LOOKUP_CLAUSE_BREAK.split(unquoted))


# HEA-394: "look it up in our chat, not on the web: URL" names the chat as the source.
_CHAT_SOURCE_NOT_WEB = re.compile(
    r"\b(?:look\w*|search|check|find)\b[^.!?\n:]{0,60}\b(?:in|through|from)\s+"
    r"(?:our|the|this)\s+(?:chat|conversation)\b[^.!?\n:]{0,20}"
    r"\b(?:not|instead\s+of|rather\s+than)\s+(?:on\s+)?the\s+(?:web|internet)\b",
    re.IGNORECASE,
)


def url_prefetch_vetoed(text: str) -> bool:
    """Shared veto for URL prefetch and URL text routing (private source or explicit cancel)."""
    from hearth_nb.reply_sanitize import fold_typographic_quotes
    from hearth_nb.trip_planning import private_trip_lookup

    if private_trip_lookup(text) or _lookup_cancel_clause(text):
        return True
    folded = fold_typographic_quotes(text)
    if _CHAT_SOURCE_NOT_WEB.search(_mask_lookup_quotes(folded)):
        return True
    if _WIKI_SOURCE_URL.search(folded) or _URL_OPEN_CANCEL.search(folded):
        return True
    # Private-source half of main's veto, ignoring private words that only occur inside a URL.
    if not web_lookup_vetoed(text):
        return False
    unquoted = _mask_lookup_quotes(re.sub(r"<?https?://\S+", "#", folded))
    # A bare "notes"/"lists" can be the requested output ("give me notes"), not a private source.
    return any(
        m[0].lower() not in ("note", "notes", "list", "lists")
        or _PRIVATE_SOURCE_CUE.search(unquoted[max(0, m.start() - 24): m.start()])
        for m in _LOOK_UP_PRIVATE_TARGET.finditer(unquoted)
    )


def user_message_implies_web_research(text: str) -> bool:
    """True for natural web requests that lack an explicit "search the web" phrase."""
    stripped = text.strip()
    if not stripped:
        return False
    if _EXACT_REPLY.match(stripped) or _MODEL_IDENTITY.match(stripped):
        return False
    if _looks_like_file_request(stripped) or _LOCAL_TARGET.search(stripped):
        return False
    if user_message_requests_stub_capability(stripped):
        return False
    if user_message_requests_preference_save(stripped):
        return False
    return bool(
        _IMPLICIT_WEB_SEARCH_VERB.search(stripped)
        or _IMPLICIT_WEB_FRESHNESS.search(stripped)
        or _is_direct_look_up_request(stripped)
    )


_CONTACT_DETAIL_NOUN = re.compile(
    r"\be-?mail address(?:es)?\b"
    r"|\bphone(?: numbers?)?(?: and| or|,|/) ?(?:an? |the |their |its )?e-?mail\b"
    r"|\be-?mail(?: and| or|,|/) ?(?:a |the |their |its )?phone(?: numbers?)?\b"
)


def user_message_requests_stub_capability(text: str) -> bool:
    """Mail/Calendar/Reminders/outbound email are stub-only until Mac bridges land."""
    from hearth_nb.calendar_read import nb_calendar_read_enabled, user_message_requests_calendar_read
    from hearth_nb.contacts.runtime import nb_contacts_enabled, user_message_requests_contact_lookup
    from hearth_nb.general_question import user_message_is_general_topic_question

    if user_message_is_general_topic_question(text):
        return False  # "How does email work?" needs an answer, not Mail (HEA-591).
    if nb_calendar_read_enabled() and user_message_requests_calendar_read(text):
        return False
    if nb_contacts_enabled() and user_message_requests_contact_lookup(text):
        return False
    from hearth_nb.directions.runtime import nb_directions_enabled, user_message_requests_travel_directions

    # Ignore quoted spans so travel wording inside another request (e.g. an email
    # search subject) does not bypass the stub-only reply.
    from hearth_nb.reply_sanitize import fold_typographic_quotes

    normalized = fold_typographic_quotes(text)
    unquoted = re.sub(r"(?:(?<=\s)|^)(['\"])[^'\"]*\1", " ", normalized)
    if nb_directions_enabled() and user_message_requests_travel_directions(unquoted):
        return False

    from hearth_nb.mail.flags import nb_mail_read_enabled

    if nb_mail_read_enabled():
        from hearth_nb.mail.runtime import user_message_requests_mail_read

        if user_message_requests_mail_read(text):
            return False

    if user_message_requests_preference_recall(text):
        return False
    # "The shop's phone number and email address" asks for a fact, not for Mail (HEA-575).
    lowered = _CONTACT_DETAIL_NOUN.sub("contact detail", text.lower())
    from hearth_nb.send.routing import user_message_is_nb_outbound_send_request

    outbound_send = user_message_is_nb_outbound_send_request(text)
    email_only_stub_cues = (
        "email ",
        "e-mail",
        "send an email",
        "send email",
        "mail ",
    )
    if re.search(
        r"what(?:'s|s| is)\s+on\s+(?:my\s+)?(?:calendar\s+)?tomorrow",
        lowered,
    ):
        return True
    if re.search(r"what(?:'s|s| is)\s+on\s+(?:my\s+)?calendar", lowered):
        return True
    cues = (
        "calendar",
        "reminder",
        "remind me",
        "my inbox",
        "search email",
        "search my email",
        "email ",
        "e-mail",
        "send an email",
        "send email",
        "mail ",
    )
    if any(cue in lowered for cue in cues):
        if outbound_send:
            if any(cue in lowered for cue in cues if cue not in email_only_stub_cues):
                return True
            if re.search(
                r"what(?:'s|s| is)\s+on\s+(?:my\s+)?(?:calendar\s+)?tomorrow",
                lowered,
            ):
                return True
            if re.search(r"what(?:'s|s| is)\s+on\s+(?:my\s+)?calendar", lowered):
                return True
            return False
        return True
    if lowered.startswith("email "):
        return not outbound_send
    return False


def user_message_needs_mac_tools(text: str) -> bool:
    """True when the user asked for file search or skill registry actions."""
    return (
        _looks_like_file_request(text)
        or _looks_like_preference_list_request(text)
        or _looks_like_skill_request(text)
    )


def _looks_like_preference_list_request(text: str) -> bool:
    lowered = text.lower()
    clues = (
        "saved preferences",
        "my preferences",
        "preferences do you have",
        "preferences have you saved",
    )
    return any(c in lowered for c in clues)


def _looks_like_file_request(text: str) -> bool:
    lowered = text.lower()
    clues = (
        "find file",
        "find my file",
        "find my ",
        "search my files",
        "search my local files",
        "local file",
        "search for file",
        "search files",
        "file named",
        "filename",
        "folder",
        "document",
        "spreadsheet",
        "on my mac",
        "on disk",
        "locate ",
        "where is my",
        "downloads folder",
        "desktop",
        ".pdf",
        ".doc",
        ".xlsx",
        ".csv",
    )
    return any(c in lowered for c in clues)


_LOOKS_LIKE_FILE_REQUEST = _looks_like_file_request


def _looks_like_skill_request(text: str) -> bool:
    lowered = text.lower()
    clues = (
        "enable skill",
        "propose skill",
        "invoke skill",
        "list skills",
        "run skill",
    )
    if any(c in lowered for c in clues):
        return True
    if re.search(r"\b(?:make|create|build)\s+(?:me\s+)?(?:a\s+)?(?:new\s+)?skill\b", lowered):
        return True
    if re.search(r"\buse my .+ skill\b", lowered):
        return True
    return False


_LOOKS_LIKE_SKILL_REQUEST = _looks_like_skill_request
