"""Per-turn browser egress host allowlist (HEA-227 / HEA-172)."""

from __future__ import annotations

import re
from collections import Counter, OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from hashlib import blake2s
from ipaddress import IPv4Address, IPv6Address
from itertools import chain
from pathlib import Path
from secrets import token_bytes
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import idna

from hearth_nb.browser.content import safe_browser_url, sanitize_browser_text
from hearth_nb.browser.evidence import (
    LINK_CLICK_MANY, LINK_CLICK_UNSURE, LINK_HOST_LIMIT, LINK_INSECURE, LINK_NOT_NAMED, LINK_NOT_REQUESTED,
    LINK_NOT_SHOWN, LINK_OTHER_SITE, LINK_PRIVATE, LINK_STAY_ON_PAGE, PageObservation,
)
from hearth_nb.browser.handoff import (
    ACCOUNT_CHANGE, SIGN_IN_STEPS, UNCLEAR_STEP, WALL_REQUEST, PageControls, handoff_url, manual_handoff,
)
from hearth_nb.browser.named_click import _NOT_A_NAME, ClickOption, NamedClick, click_note, matching_options, named_clicks
from hearth_nb.browser.page_scripts import asks_for_change
from hearth_nb.browser.private_hosts import host_name_is_public
from hearth_nb.browser.site_links import same_site, site_host, site_links_requested, stay_on_page_requested
from hearth_nb.egress_hosts import host_from_https_url, normalize_egress_host
from hearth_nb.egress_policy import log_tool_redirect
from hearth_nb.flags import nb_browser_actions_enabled, nb_browser_click_by_name_enabled, nb_browser_form_controls_enabled
from hearth_nb.secret_redaction import redact_secrets

PAGE_UNAVAILABLE = "The current browser page is no longer available."

# Stable across turns in this process without publishing a guessable hash of a private URL.
_PAGE_REFERENCE_KEY = token_bytes(32)
_MAX_URL_DECODE_PASSES = 16
_USER_HOST = re.compile(
    r"(?P<url>https?://[^\s<>\"']+)|(?<![\w.。．｡-])(?P<host>(?:[\w-]+[.。．｡])+[\w-]+)",
    re.IGNORECASE,
)
_APOSTROPHE_TRANSLATION = str.maketrans("‘’ʼ´", "''''")
_ADDRESS_CHARS = r"[^\s<>\"'“”«»‹›`]"
_INTENT_ADDRESS = re.compile(
    rf"\b[a-z][a-z0-9+.-]*://{_ADDRESS_CHARS}+"
    rf"|(?<![\w.。．｡-])(?:[\w-]+[.。．｡])+[a-z][\w-]*(?::\d+)?(?:[/?#]{_ADDRESS_CHARS}*)?",
    re.IGNORECASE,
)
_LIST_MARKER = r"(?:[0-9]{1,9}[.)]|[-*+•])[ \t]+"
_NON_PLAIN_TEXT = re.compile(rf"`|^(?: {{4}}| *\t|[ \t]*(?:{_LIST_MARKER})*(?:~~~|>))", re.MULTILINE)
_LEADING_LIST_MARKER = re.compile(rf"^ {{0,3}}{_LIST_MARKER}")
_PROHIBITION = re.compile(
    r"\b(?:not|never|no|nobody|without|avoid|ignore|refrain|stop|forbid(?:den)?|dont"
    r"|refuse[sd]?|decline[sd]?|cannot|unable|prohibit(?:s|ed|ion)?|off(?:\s+|-)limits)\b|n't\b"
)
_UNIT_BREAK = re.compile(r"[.!;…]+")
_LOCAL_ACTION = re.compile(
    r'(?P<lead>^|[.!?]\s+|\b(?:and|then)\s+)(?:browser_)?(?P<kind>click|(?P<fill>fill)) (?P<target>#[A-Za-z][A-Za-z0-9_-]{0,63})'
    r'(?(fill) with (?:"(?P<value>[^"\n]*)"|saved detail (?P<detail>[a-z][a-z0-9_]{0,63})))(?=\s*(?:[.,;]|$|(?:and|then)\b))',
    re.IGNORECASE,
)
# HEA-663: with a condition or a choice in the request, whether to make the edit is the model's decision.
_CONDITIONAL = re.compile(
    r"\b(?:if|unless|whether|when(?:ever)?|until|once|which(?:ever)?|whatever|or|otherwise|else|only|depending|provided"
    r"|assuming|as long as|in case|should|except|cheap(?:er|est)|better|best|maybe|perhaps|ask me|check with me|wait)\b"
)
_CLAIMED_EDIT = re.compile(
    r"\b(?:I(?:['\u2019]ve| have)?|has been|have been|was|were|is now|are now) (?:now |also |successfully |already )*"
    r"(?:clicked|selected|ticked|filled|chose|chosen|added|marked)\b", re.IGNORECASE)
_NEGATED = re.compile(r"\b(?:no|not|none|nothing|neither|never|without|whether|if)\b|n['\u2019]t\b", re.IGNORECASE)
_EditKey = tuple[str, str, str, str | None]
_EditRequest = tuple[str | int, str, str, str | None]
_SAVED_FILL_FIELDS = frozenset({"display_name", "home_city", "favorite_color"})

_INTENT_PREFIX = re.compile(
    r"(?:(?:please|now|then|ok|okay|first|next|finally|go ahead and"
    r"|use (?:your|the) browser(?: to)?"
    r"|(?:after|before) (?:reading|summarizing) the (?:article|page))(?:[,:] *| ))*"
)
_FILL_REQUEST = re.compile(
    rf"(?:^|[.!?,;\n]|\b(?:and|then)\b)\s*{_INTENT_PREFIX.pattern}(?:browser_)?fill\b", re.IGNORECASE
)
_FILL_VALUE = re.compile(r'\b(?:browser_)?fill[ \t]+[^"\n]*?\bwith[ \t]+"([^"\n]+)"', re.IGNORECASE)
_FORM_FILL = re.compile(r"(?:\s+(?:in|out))?(?:\s+[\w-]+){0,5}\s+form\b", re.IGNORECASE)
_FORM_ADVANCE_STOP = re.compile(
    r"\b(?:(?:do not|don't|never) (?:advance|continue|click (?:next|continue))"
    r"|(?:no|without|stop before) (?:advancing|continuing|(?:clicking )?(?:the )?(?:next|continue)))\b"
)
_ACTION_JOIN = re.compile(r" *, *(?:and )?(?:then )?| and (?:then )?| then ")
_FOLLOW_VERB = r"(?:follow|open|click(?: on)?|tap(?: on)?|visit|go to|navigate to)"
_LINK_QUANTIFIER = r"(?:any|all|each|every|some) (?:available )?"
_LINK_DETERMINER = r"(?:the|a|an|that|this|these|those|(?:one|any|each|some|either|all|both) of the|all the|both)"
_LINK_ORDINAL = r"(?:first|second|third|fourth|fifth|last|next|top|bottom|other|main|external|1st|2nd|3rd|[45]th)"
_QUOTED_LABEL = r"""(?:"[^"]{1,80}"|'[^']{1,80}'|“[^”]{1,80}”)"""
# A fixed set of link descriptors keeps a different noun phrase from becoming a lookup.
_LINK_DESCRIPTOR = rf"(?:docs|documentation|pricing|partner|open source|step (?:one|two|three)|{_QUOTED_LABEL})"
_LINK_QUALIFIERS = rf"(?:{_LINK_DETERMINER} (?:{_LINK_ORDINAL} )?|{_LINK_ORDINAL} )(?:{_LINK_DESCRIPTOR} )?"
_NAMED_LINK_FOLLOW = re.compile(
    rf"\b{_FOLLOW_VERB}\s+(?:{_LINK_QUALIFIERS}|{_LINK_QUANTIFIER}(?:{_LINK_DESCRIPTOR} )?"
    rf"|{_LINK_DESCRIPTOR} )?links?\b", re.I,
)
_POSITIONED_FOLLOW = re.compile(rf"\b{_FOLLOW_VERB} (?:{_LINK_DETERMINER} )?({_LINK_ORDINAL})\b", re.I)
_LINK_POSITIONS = dict(zip(("first", "1st", "second", "2nd", "third", "3rd", "fourth", "4th",
                            "fifth", "5th", "last"), (1, 1, 2, 2, 3, 3, 4, 4, 5, 5, -1)))
_PAGE_LOCATION = (
    r"(?:\0|(?:the|this|that) (?:page|site|article|post|email)"
    r"|(?:the|your) browser"
    r"|the (?:top|bottom|end|sidebar|footer|header|menu|navigation)(?: of (?:the|this) page)?)"
)
# Unquoted labels and topics are short noun phrases. Keep conjunctions,
# subordinate clauses and postmodifier boundaries out of their word slots.
_TOPIC_WORD = (
    r"(?!(?:and|or|but|then|which|who|whom|that|whose|where|when|while|if|unless|once|until"
    r"|i|we|me|my|our|us|you|your|he|she|they|it|them|their|his|her|will|would|should|could|might"
    r"|can|may|must|myself|ourselves|yourself|later|tomorrow|after|before|because|so|as"
    r"|is|was|are|were|be|been|do|does|did|said|says|told|tell|asked|wrote"
    r"|the|a|an|this|these|those|about|at|for|from|in|on|to|with"
    r"|labeled|labelled|named|called|titled)\b)[a-z0-9][a-z0-9'-]*"
)
_TOPIC = rf"{_TOPIC_WORD}(?: {_TOPIC_WORD}){{0,3}}"
_LABEL = rf"(?:{_QUOTED_LABEL}|{_TOPIC})"
_LINK_POSTMODIFIERS = (
    rf"(?: (?:(?:on|in|at|from) {_PAGE_LOCATION}"
    rf"|(?:to|for|about) (?:(?:the|a|an) )?(?:{_TOPIC}|\0)"
    rf"|(?:labeled|labelled|named|called|titled|whose label is) {_LABEL})){{0,2}}"
)
_IN_BROWSER = r"(?: in (?:the|your) browser)?"
_NO_DOWNLOAD = r"(?:do\s+not|don't|never)\s+download\s+anything"


def _intent_action_pattern(*, actions_enabled: bool = False) -> re.Pattern[str]:
    links = rf"{_LINK_QUALIFIERS}links?"
    extra_actions = ""
    if actions_enabled:
        links = rf"(?:{links}|{_LINK_QUANTIFIER}links?(?: you (?:find|see))?)"
        extra_actions = rf"|compare (?:what you find|(?:the )?{_TOPIC})|{_NO_DOWNLOAD}"
    return re.compile(
        rf"(?:(?P<follow>(?:{_FOLLOW_VERB}|(?:find|get|locate) and {_FOLLOW_VERB}) "
        rf"{links}{_LINK_POSTMODIFIERS})"
        rf"|{_FOLLOW_VERB} (?P<pronoun>it|them)"
        rf"|(?:open|visit|go to|navigate to|load) \0{_IN_BROWSER}"
        rf"|(?:find|get) {_LINK_QUALIFIERS}(?P<lookup>links?){_LINK_POSTMODIFIERS}"
        rf"|(?:find|locate) the (?:{_TOPIC_WORD} ){{0,3}}section"
        r"|(?:(?:run|use|call) )?browser_[a-z_]+"
        r"|use only the read-only browser tools \(browser_open, browser_find_links, browser_read\)"
        r"|(?:read|summarize) (?:the (?:page|article)|it|them)"
        r"|thanks|thank you|hi|hello"
        r"|(?:tell me|let me know|report back with|reply with) (?:what (?:you see|you find|you found|it says|the page says)"
        r"|the (?:(?:product|verification|page|link|final) )?(?:title|summary|result|results|answer|heading|price|token|url)"
        r"(?: (?:of|from|on) (?:the (?:page|article|link)|\0))?(?: only)?)"
        r"|report back"
        rf"{extra_actions})(?=$|{_ACTION_JOIN.pattern})"
    )


_INTENT_ACTION = _intent_action_pattern()
_INTENT_ACTION_WITH_EDITS = _intent_action_pattern(actions_enabled=True)

MAX_BROWSER_HOSTS_PER_TURN = 3
MAX_REDIRECT_HOPS = 5

READ_ONLY_NAVIGATION_REFUSAL = (
    "BROWSER_REFUSED: read-only browser slice allows GET navigation only; "
    "submits, downloads, and logins are blocked."
)


def hosts_named_in_user_turn(text: str) -> frozenset[str]:
    found: set[str] = set()
    for match in _USER_HOST.finditer(text or ""):
        if url := match["url"]:
            host = host_from_https_url(navigation_url(url.rstrip(".,);")))
        else:
            host = host_from_https_url(navigation_url(f"https://{match['host']}"))
            suffix = host.rsplit(".", 1)[-1] if host else ""
            if not host or "_" in host or not re.fullmatch(r"[a-z]{2,}|xn--[a-z0-9-]+", suffix):
                continue
        if host:
            found.add(host)
    return frozenset(found)


def _named_action_urls(text: str) -> Iterable[str]:
    for match in _INTENT_ADDRESS.finditer(text):
        address = match[0].rstrip(".,);")
        if re.match(r"[a-z][a-z0-9+.-]*://", address, re.IGNORECASE):
            if normalized := navigation_url(address):
                yield normalized
        elif (match.start() == 0 or text[match.start() - 1] not in "/\\:@%?&#=+-'") and (
            match.end() == len(text) or text[match.end()] != "@"
        ):
            normalized = navigation_url(f"https://{address}")
            host = host_from_https_url(normalized)
            suffix = host.rsplit(".", 1)[-1] if host else ""
            if host and "_" not in host and re.fullmatch(r"[a-z]{2,}|xn--[a-z0-9-]+", suffix):
                yield normalized


def _mask_intent_address(match: re.Match[str]) -> str:
    address = match[0].rstrip(".!?,;:)]}…")
    # Keep punctuation for sentence detection and an opaque target for verbs.
    return "\0" + match[0][len(address):]


# HEA-643: "Open https://… and click X" is a command to use the page, even when "browser" isn't named.
_PAGE_ACTION = r"(?:browser_)?(click(?![- ](?:through|rates?)\b)|fill(?! (?:me|us) in\b)|submit)\b"
_COMMAND_LEAD = (
    r"(?:^|[.!\n])\s*(?:(?:please|now|hey|hi|hello|hearth|ok|okay|first|(?:can|could|would|will) you"
    r"|i(?:'d like| want| need) you to)[,:]?\s+)*"
)
_ACTION_CLAUSE = re.compile(
    rf"(?:[.,;!\n]\s*|\b(?:and|then)\s+)(?:(?:and|then|please|now|next|finally)[,:]?\s+)*{_PAGE_ACTION}"
)
_OPEN_THEN_ACT = re.compile(
    rf"{_COMMAND_LEAD}(?:open|visit|load|pull up|on|at|(?:go|browse|navigate|head) to)\b[^.!?\n\0]{{0,40}}\0"
)
_ACT_ON_ADDRESS = re.compile(rf"{_COMMAND_LEAD}{_PAGE_ACTION}[^!?\n\0]{{1,120}}\b(?:on|at|in)\b[^.!?\n\0]{{0,20}}\0")

_OPEN_COMMAND = r"(?:open|visit|load|pull up|(?:go|browse|navigate|head) to)"
_ACTION_SEPARATOR = r"(?:\s+(?:and (?:then )?|then )|[.,!;]\s+(?:(?:and|then) )?)"
_TICK_COMMAND = re.compile(rf"{_COMMAND_LEAD}(?:{_OPEN_COMMAND} (?:[\"']\0[.!?,;:]*[\"']|\0){_ACTION_SEPARATOR})?tick\b")
_CONTROL_ADDRESS = r'''(?P<address>"https?://[^"\s<>]+"|'https?://[^'\s<>]+'|https?://[^\s<>"']+?)'''
_CONTROL_NAME = rf"(?P<verb>tick|click) (?:the )?(?P<name>{_QUOTED_LABEL}|{_TOPIC})(?: (?:check ?box|box|button))?"
_CONTROL_CONDITION = re.compile(r"\b(?:pending|awaiting|contingent|upon|either)\b")
_CONTROL_REPORT = r"(?:[.,;!]\s+| and )(?:please )?tell me (?:what is selected|what opened|what it says)"
_CONTROL_COMMANDS = tuple(re.compile(rf"{_COMMAND_LEAD}{command}(?:{_CONTROL_REPORT})?[.!]?\s*$", re.I) for command in (
    rf"{_OPEN_COMMAND} {_CONTROL_ADDRESS}{_ACTION_SEPARATOR}{_CONTROL_NAME}",
    rf"{_CONTROL_NAME} (?:on|at|in) {_CONTROL_ADDRESS}",
))
NAMED_CONTROL_UNAVAILABLE = "I couldn't verify a unique supported control on the exact page you named. Nothing was clicked."


_FOLLOWUP_NAME = rf'(?P<name>{_QUOTED_LABEL}|{_TOPIC}(?: in)?)'
_FOLLOWUP_COMMAND = re.compile(rf"{_COMMAND_LEAD}(?P<verb>click|tap|tick) (?:on )?(?:the )?{_FOLLOWUP_NAME}[.!]?\s*$", re.I)
_FOLLOWUP_CHOICE = re.compile(rf"{_FOLLOWUP_NAME}[.!]?\s*$", re.I)
_CHECKBOX_ID = re.compile(r"input checkbox .* \(use ID ([A-Za-z][A-Za-z0-9_-]{0,63})\) (un)?checked")
_ThreadKey = tuple[str, str, str, str]


@dataclass(frozen=True)
class _RecentPage:
    url: str
    user_hosts: frozenset[str]
    choices: tuple[ClickOption, ...]
    tick: bool


# Only page addresses and the choices actually offered survive a typed turn.
_recent_pages: OrderedDict[_ThreadKey, _RecentPage] = OrderedDict()


def _checkbox_states() -> dict[str, bool]:
    from hearth_nb.browser.runtime import browser_session

    page = getattr(browser_session(), "page", None)
    return {match[1]: not match[2] for row in PageControls(page.html).targets
            if (match := _CHECKBOX_ID.fullmatch(row))} if page else {}


def _has_tick_command(text: str) -> bool:
    body = text.lower().translate(_APOSTROPHE_TRANSLATION).replace('“', '"').replace('”', '"')
    return bool(_TICK_COMMAND.search(_INTENT_ADDRESS.sub(_mask_intent_address, body)))


def _local_named_click(text: str) -> tuple[NamedClick, bool] | None:
    original = text.strip()
    source = original.translate(_APOSTROPHE_TRANSLATION).replace('“', '"').replace('”', '"')
    if "\0" in original or _NON_PLAIN_TEXT.search(text):
        return None
    # Full command grammar: any condition or choice outside the name prevents a grant.
    for pattern in _CONTROL_COMMANDS:
        if match := pattern.fullmatch(source):
            name = match["name"]
            quoted = name.startswith(("'", '"'))
            if not quoted and any(pattern.search(name.casefold()) for pattern in (_CONDITIONAL, _PROHIBITION, _CONTROL_CONDITION)):
                return None
            if not quoted and _NOT_A_NAME.fullmatch(name.casefold()):
                return None
            start, end = match.span("address")
            address = original[start + 1:end - 1] if source[start] in "'\"" else original[start:end]
            if page := navigation_url(address):
                if address.partition("#")[0].endswith("?") and "?" not in page:
                    page += "?"
                suffix = "#" + address.partition("#")[2] if "#" in address else ""
                return (NamedClick(page + suffix, " ".join((name[1:-1] if quoted else name).casefold().split()), quoted),
                        match["verb"].casefold() == "tick")
    return None


def requested_page_actions(text: str, *, tick: bool = True) -> frozenset[str]:
    """The actions the user commands on a page whose address they gave, or an empty set.

    Unlike ``page_actions_requested``, this does not depend on the browser-actions flag.
    """
    from hearth_nb.turn_policy import user_message_contains_https_url

    if not user_message_contains_https_url(text):
        return frozenset()
    body = text.replace("\r", "\n").translate(_APOSTROPHE_TRANSLATION).lower()
    if "\0" in body or _NON_PLAIN_TEXT.search(body):
        return frozenset()
    masked = _INTENT_ADDRESS.sub(_mask_intent_address, body)
    found = {match[1] for match in _ACT_ON_ADDRESS.finditer(masked)}
    if tick and _has_tick_command(body):
        found.add("click")
    if opened := _OPEN_THEN_ACT.search(masked):
        found.update(match[1] for match in _ACTION_CLAUSE.finditer(masked, opened.end()))
    return frozenset(found)


def page_actions_requested(text: str) -> frozenset[str]:
    """The actions the user commands on a page whose address they gave, or an empty set.

    This only chooses tools. Each action still passes the checks in ``browser/actions.py``.
    """
    if not nb_browser_actions_enabled():
        return frozenset()
    return requested_page_actions(text, tick=nb_browser_click_by_name_enabled())


def browser_form_request(text: str) -> bool:
    if not nb_browser_form_controls_enabled():
        return False
    plain = _INTENT_ADDRESS.sub(_mask_intent_address, text)
    return not _NON_PLAIN_TEXT.search(plain) and any(
        _FORM_FILL.match(plain, match.end()) for match in _FILL_REQUEST.finditer(plain)
    )


def _without_form_exclusion(text: str, label: str) -> str:
    """Ignore a whole exclusion for a named checkbox while retaining action stops."""
    if not label or _FORM_ADVANCE_STOP.match(f"no {label}"):
        return text
    return re.sub(rf"\b(?:no|without) (?:the )?{re.escape(label)}(?=$|[.,;!?]| (?:and|but|then)\b)", "", text)


def user_turn_requests_link_follow(text: str, *, actions_enabled: bool = False) -> bool:
    """Grant link-follow intent only when the whole turn parses as allowed actions."""
    body = (text or "").replace("\r\n", "\n").replace("\r", "\n").translate(_APOSTROPHE_TRANSLATION)
    if "\0" in body or _NON_PLAIN_TEXT.search(body):
        return False

    masked = _INTENT_ADDRESS.sub(_mask_intent_address, body.lower())
    prohibition_text = re.sub(rf"\b{_NO_DOWNLOAD}\b", "", masked) if actions_enabled else masked
    if "?" in masked or _PROHIBITION.search(prohibition_text):
        return False
    if actions_enabled:
        masked = re.sub(rf"\bfill(?: (?:in|out))?(?: (?:the|this) form)?(?=$|[.!;…\n]|{_ACTION_JOIN.pattern})",
                        "browser_fill", masked)

    intent_action = _INTENT_ACTION_WITH_EDITS if actions_enabled else _INTENT_ACTION
    found_follow = False
    previous_lookup = None
    for line in masked.split("\n"):
        line = _LEADING_LIST_MARKER.sub("", line, count=1)
        for part in _UNIT_BREAK.split(line):
            unit = " ".join(part.split())
            position = 0
            while position < len(unit):
                start = _INTENT_PREFIX.match(unit, position).end()
                if re.search(r"\b(?:reading|summarizing)\b", unit[position:start]):
                    previous_lookup = None
                action = intent_action.match(unit, start)
                if action is None:
                    return False
                if pronoun := action["pronoun"]:
                    if previous_lookup != ("link" if pronoun == "it" else "links"):
                        return False
                    found_follow = True
                elif action["follow"]:
                    found_follow = True
                previous_lookup = action["lookup"]
                position = action.end()
                if position < len(unit):
                    position = _ACTION_JOIN.match(unit, position).end()
                    if position == len(unit):
                        return False
    return found_follow


def _idna_host(host: str) -> str:
    if not host.isascii():
        host = idna.encode(host, uts46=True).decode("ascii")
    return host.lower()


def _remove_dot_segments(path: str) -> str:
    segments = path.split("/")[1:]
    kept: list[str] = []
    for index, segment in enumerate(segments):
        dot = segment.lower().replace("%2e", ".")
        if dot not in {".", ".."}:
            kept.append(segment)
            continue
        if dot == ".." and kept:
            kept.pop()
        if index == len(segments) - 1:
            kept.append("")
    return "/" + "/".join(kept)


def navigation_url(url: str) -> str:
    """Compare the request URL without a fragment or an explicit default port."""
    try:
        parts = urlsplit(url.strip())
        host = _idna_host(parts.hostname or "")
        port = parts.port
        if "[" in parts.netloc and not re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]*)?", parts.netloc):
            return ""
        # Guard against the fetch client's interpreting a host as a different IP literal.
        last_label = host.rstrip(".").rsplit(".", 1)[-1]
        if ":" in host:
            host = IPv6Address(host).compressed
        elif last_label.isdecimal() or re.fullmatch(r"0x[0-9a-f]*", last_label):
            host = str(IPv4Address(host.rstrip(".")))
    except (ValueError, UnicodeError):
        return ""
    if (
        parts.scheme not in {"http", "https"}
        or parts.username is not None
        or not re.fullmatch(r"[a-z0-9._:-]+", host)
    ):
        return ""
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != (443 if parts.scheme == "https" else 80):
        authority = f"{authority}:{port}"
    path = _remove_dot_segments(parts.path.replace("\\", "/") or "/")
    path = quote(path, safe="/%:@!$&'()*+,;=-._~[]|")
    query = quote(parts.query, safe="/%?:@!$&()*+,;=-._~[]|")
    return urlunsplit((parts.scheme, authority, path, query, ""))


def _page_reference(normalized_url: str) -> str:
    return blake2s(normalized_url.encode(), key=_PAGE_REFERENCE_KEY, digest_size=6).hexdigest()


MASKED_VALUE = "\u2022\u2022\u2022\u2022"


def mask_values(text: str, values: Iterable[str]) -> str:
    """Hide form values (HEA-339). Short ones only inside quotes, so prose stays readable."""
    for value in sorted({v.strip() for v in values if v.strip()}, key=len, reverse=True):
        escaped = re.escape(value)
        if len(value) >= 4:
            pattern = rf"(?<!\w){escaped}(?!\w)"
        else:
            pattern = rf"(?<=[\"'\u201c\u2018]){escaped}(?=[\"'\u201d\u2019])"
        text = re.sub(pattern, MASKED_VALUE, text, flags=re.IGNORECASE)
    return text


class BrowserHostScope:
    def __init__(
        self, *, user_turn_text: str, page_observations: list[PageObservation] | None = None
    ) -> None:
        self.page_observations = [] if page_observations is None else page_observations
        self.tool_result_bucket: Path | None = None
        # HEA-332: True once the runner ran without a workspace, so nanobot cannot offload
        # oversized results and shows the model the plain body[:4000] truncation instead.
        self.tool_results_truncated_inline = False
        # HEA-332: the runner's max_tool_result_chars, recorded alongside the bucket.
        self.tool_result_char_limit: int | None = None
        # HEA-332: acquisition observations, parallel to the tool observations appended by
        # the calling tool. Prefetch reads the filtering signal acquisition recorded.
        self.page_acquisitions: list[PageObservation] = []
        self._user_hosts = hosts_named_in_user_turn(user_turn_text)
        self.actions_enabled = nb_browser_actions_enabled()
        self.request = user_turn_text
        intent_text = user_turn_text
        if self.actions_enabled:
            intent_text = _LOCAL_ACTION.sub(r"\g<lead>browser_\g<kind>", intent_text)
        self._follow_intent = user_turn_requests_link_follow(intent_text, actions_enabled=self.actions_enabled)
        self._user_urls = set(_named_action_urls(user_turn_text)) if self.actions_enabled else set()
        self.site_links = site_links_requested(user_turn_text)
        self.stay_on_page = not self._follow_intent and stay_on_page_requested(user_turn_text)
        self._site_navigation = False
        # HEA-658: names still to click, in the user's order. "Click the … link" keeps its own rules.
        enabled = nb_browser_click_by_name_enabled() and not self._follow_intent
        local = _local_named_click(user_turn_text) if enabled else None
        self.local_named, self.tick_requested = local or (None, False)
        self.tick_requested |= enabled and _has_tick_command(user_turn_text)
        self.named_clicks = () if self._follow_intent or self.tick_requested else named_clicks(user_turn_text)
        if self.local_named:
            self._user_urls = {navigation_url(self.local_named.page)}
            if not self.named_clicks or self.named_clicks[0].page != self.local_named.page:
                self.named_clicks = (self.local_named,)
        self.named_control_target = ""
        self.named_control_note = ""
        self.named_control_tried = False
        self.click_by_name = bool(self.named_clicks)
        self._click_options: tuple[ClickOption, ...] | None = None
        self._opening_named_link = False
        self._followup_thread: _ThreadKey | None = None
        self._followup_page = ""
        self._followup_tick = False
        self._offered_choices: tuple[ClickOption, ...] = ()
        self._clarification: tuple[ClickOption, ...] = ()
        self._clarification_page = ""
        self._followup_reply = ""
        self._handoff_page = ""
        # Detect fills for redaction before enforcing the stricter local action policy.
        self._fill_values = tuple(value.casefold() for value in _FILL_VALUE.findall(user_turn_text))
        self._fill_requested = bool(_FILL_REQUEST.search(_INTENT_ADDRESS.sub(_mask_intent_address, user_turn_text)))
        self.form_source = _INTENT_ADDRESS.sub(" ", user_turn_text) if browser_form_request(user_turn_text) else ""
        self._form_constraints = re.sub(
            r"\b(?:do not|don't|never) (?:submit|confirm|book|pay)\b"
            r"|\bstop before (?:clicking (?:the )?)?(?:submit(?:ting)?|confirm(?:ing)?|book(?:ing)?|pay(?:ing)?)\b",
            "", " ".join(self.form_source.casefold().translate(_APOSTROPHE_TRANSLATION).split()),
        ).strip()
        self.form_values: dict[tuple[str, str], str] = {}
        self.form_problems: dict[str, str] = {}
        # Integer origins refer to a position on the source page. Zero means any followed link.
        self._local_actions: set[_EditRequest] = set()
        self._saved_details: dict[_EditRequest, str] = {}
        self._edit_order: list[_EditRequest] = []  # HEA-663: in the user's order, when nothing in the request is conditional.
        self._conditional = False
        self._filled_details: list[str] = []
        if self.actions_enabled:
            local_context = _USER_HOST.sub("\0", user_turn_text).lower().translate(_APOSTROPHE_TRANSLATION)
            if not (_NON_PLAIN_TEXT.search(user_turn_text) or _PROHIBITION.search(local_context)):
                page: str | int = ""
                start = 0
                for edit in _LOCAL_ACTION.finditer(user_turn_text):
                    context = user_turn_text[start:edit.start()].rstrip(" ,;")
                    for url in _named_action_urls(context):
                        page = url
                    if follow := _NAMED_LINK_FOLLOW.search(context):
                        ordinal = _POSITIONED_FOLLOW.match(follow[0])
                        page = _LINK_POSITIONS.get(ordinal[1].lower(), 0) if ordinal else 0
                    elif user_turn_requests_link_follow(context):
                        page = 0
                    value = edit["value"]
                    if detail := edit["detail"]:
                        # Saved values require an explicit page and field in the user's turn.
                        if not isinstance(page, str) or not page:
                            continue
                        value = f"saved:{detail.lower()}"
                    request = (page, edit["kind"].lower(), edit["target"], value)
                    if detail:
                        self._saved_details[request] = detail.lower()
                    self._local_actions.add(request)
                    self._edit_order.append(request)
                    start = edit.end()
                named = [request[1:] for request in self._edit_order]
                self._conditional = bool(_CONDITIONAL.search(local_context))
                if len(set(named)) != len(named) or self._conditional:
                    self._edit_order = []
        # HEA-607: edits need a page that can't change by itself. A read-only request may run the page's scripts.
        self.edits_requested = bool(self._local_actions or self._fill_requested or self.form_source or self.local_named) or asks_for_change(
            _NAMED_LINK_FOLLOW.sub(" ", _INTENT_ADDRESS.sub(_mask_intent_address, user_turn_text)))
        self.last_page = ""
        self.completed_actions: list[str] = []
        self.edits: dict[_EditKey, bool] = {}
        self.edit_refused = False  # The model tried a control or value the user didn't name.
        self.handoff = ""
        self.takeover_url = self.takeover_step = ""
        self.takeover_recovery = False
        self.signed_in_profile = False
        self.owner_typed_private_turn = False
        self.failure = ""  # Edit verification failure.
        self.unresolved_open_failures: dict[str, str] = {}  # Normalized URL to safe display URL.
        self.open_failure = ""  # HEA-425: why the current open failed, set by the backend.
        self.open_failure_reasons: dict[str, str] = {}  # Normalized URL to its fixed reason.
        self.unavailable_pages: set[str] = set()
        self._opened_hosts: set[str] = set()
        self._redirect_hosts: set[str] = set()
        self._link_navigation = False
        self._nav_url = ""
        self._nav_host: str | None = None
        self._document_url = ""
        self._page_url = ""
        self._followed_positions: tuple[int, ...] = ()
        self._page_links: frozenset[str] = frozenset()
        self._shown: set[str] = set()
        self._shown_order: tuple[str, ...] = ()
        self._pending_listings: dict[str, tuple[str, ...]] = {}

    def bind_followup(self, thread: _ThreadKey, *, allow_action: bool) -> bool:
        self._followup_thread = thread
        recent = _recent_pages.get(thread)
        if recent is None:
            return False
        # Choices belong to the next eligible typed turn. A new question can replace them.
        if recent.choices:
            _recent_pages[thread] = replace(recent, choices=(), tick=False)
        if not allow_action or self.named_clicks or self._user_hosts or _NON_PLAIN_TEXT.search(self.request):
            return False
        source = self.request.strip().translate(_APOSTROPHE_TRANSLATION).replace('“', '"').replace('”', '"')
        command = _FOLLOWUP_COMMAND.fullmatch(source)
        match = command or (_FOLLOWUP_CHOICE.fullmatch(source) if recent.choices else None)
        if not match:
            return False
        name = match["name"]
        quoted = name.startswith(("'", '"'))
        words = " ".join((name[1:-1] if quoted else name).casefold().split())
        if not quoted and (_NOT_A_NAME.fullmatch(words) or any(
            rule.search(words) for rule in (_CONDITIONAL, _PROHIBITION, _CONTROL_CONDITION)
        )):
            return False
        click = NamedClick(recent.url, words, quoted)
        if not command:
            self._offered_choices = matching_options(click, recent.choices)
            if not self._offered_choices:
                return False
        self._followup_page = recent.url
        self._followup_tick = command["verb"].casefold() == "tick" if command else recent.tick
        self._user_hosts = recent.user_hosts
        self._user_urls = {navigation_url(recent.url)}
        self._follow_intent = self.site_links = self.stay_on_page = self.tick_requested = False
        self.named_clicks = (click,)
        self.click_by_name = self.edits_requested = True
        return True

    def remember_followup_page(self) -> None:
        thread = self._followup_thread
        if thread is None or self.signed_in_profile:
            return
        for obs in reversed(self.page_observations):
            if (obs.tool not in {"browser_open", "browser_prefetch"}
                    or obs.outcome in {"failed", "refused"} or not obs.final_url):
                continue
            if obs.final_url == self._handoff_page and obs.outcome != "text":
                continue  # A barrier can stop a page load before the browser shows the page.
            host = host_from_https_url(navigation_url(obs.final_url))
            if not host or not self._may_reach(host):
                continue
            choices = self._clarification if not self.handoff and obs.final_url == self._clarification_page else ()
            # Reopening a followed link or redirect grants no new private-network access.
            _recent_pages[thread] = _RecentPage(obs.final_url, self._user_hosts & {host}, choices, self._followup_tick)
            _recent_pages.move_to_end(thread)
            if len(_recent_pages) > 256:
                _recent_pages.popitem(last=False)
            return

    def note_page(self, url: str, hrefs: Iterable[str], *, followed: tuple[int, ...] = ()) -> None:
        if url:
            self.last_page = url
        self._page_url = url
        self._followed_positions = followed
        self._page_links = frozenset(hrefs)
        self._clear_link_grants()

    def _clear_link_grants(self) -> None:
        self._shown.clear()
        self._shown_order = ()
        self._pending_listings.clear()
        self._click_options = None
        self.named_control_note = self.named_control_target = ""

    def on_local_named_page(self, url: str) -> bool:
        normalized = navigation_url(url)
        _, marker, fragment = url.partition("#")
        if normalized and url.partition("#")[0].endswith("?") and "?" not in normalized:
            normalized += "?"
        return bool(self.local_named and not self.signed_in_profile and normalized
                    and url == self._page_url and normalized + marker + fragment == self.local_named.page)

    def match_local_controls(self, rows: list) -> tuple[int, ...]:
        options = (ClickOption("box", str(index), label)
                   for index, (kind, _, _, labels) in enumerate(rows)
                   if not self.tick_requested or kind == "checkbox" for label in labels)
        return tuple(dict.fromkeys(int(option.target) for option in matching_options(self.local_named, options)))

    def note_local_controls(self, rows: list) -> int | None:
        self.named_control_note = self.named_control_target = ""
        if self.failure == LINK_CLICK_MANY:
            self.named_control_note = LINK_CLICK_MANY
            return None
        matches = self.match_local_controls(rows)
        if not self.tick_requested and not any(rows[index][:2] == ["button", False] for index in matches):
            return None  # The existing named link and ID paths retain their grants.
        self.named_control_note = LINK_CLICK_MANY if len(matches) > 1 else NAMED_CONTROL_UNAVAILABLE
        if len(matches) == 1 and not any(rows[matches[0]][1:3]) and not self.named_control_tried:
            self.named_control_target = f"label:{self.local_named.name}"
            self.named_control_note = f"Call browser_click with target {self.named_control_target} for the requested control."
            return matches[0]
        return None

    def note_click_options(self, page_url: str, links: Iterable[tuple[str, str]], controls: Iterable[ClickOption]) -> str:
        """HEA-658: record what the page offers, and return the note about the name the user gave."""
        if page_url != self._page_url or not self._on_named_page():
            return ""
        if self.named_control_tried:
            return ""
        if self.tick_requested or self.named_control_note:
            if self.named_control_note == LINK_CLICK_MANY:
                self.failure = LINK_CLICK_MANY
            return self.named_control_note or NAMED_CONTROL_UNAVAILABLE
        by_address = {(navigation_url(href), label): ClickOption("link", href, label)
                      for href, label in links if href in self._page_links}
        states = _checkbox_states() if self._followup_tick else {}
        self._click_options = (
            tuple(option for option in controls if option.kind == "box" and option.target in states)
            if self._followup_tick else (*by_address.values(), *controls)
        )
        matches = self.click_matches() or ()
        if self._followup_thread:
            self._clarification = ()
            if matches and (len(matches) > 1 or len(self._offered_choices) > 1):
                offered = []
                for option in matches[:8]:
                    label = " ".join(option.label.split())
                    safe_label = redact_secrets(sanitize_browser_text(label))[:100]
                    if safe_label and safe_label == label:
                        offered.append((option, safe_label))
                self._clarification = tuple(option for option, _ in offered)
                self._clarification_page = page_url
                question = LINK_CLICK_MANY if len(matches) > 1 else "The choices changed. Which one do you mean?"
                self._followup_reply = "\n".join((question, *(f"- {label}" for _, label in offered)))
            elif self._followup_page:
                self._followup_reply = (
                    "The requested box is already checked." if matches and states.get(matches[0].target)
                    else "" if matches else "I couldn't verify that choice on the current page. Nothing was clicked."
                )
        return click_note(self.named_clicks[0].name, matches)

    def _on_named_page(self) -> bool:
        return bool(self.named_clicks) and not self.signed_in_profile and (
            self._followup_page == self._page_url if self._followup_page
            else same_site(self.named_clicks[0].page, self._page_url)
        )

    def click_matches(self) -> tuple[ClickOption, ...] | None:
        """What the next name matches on this page, one per address, or None when there is nothing to match."""
        if self._click_options is None or not self._on_named_page() or self.tick_requested or self.named_control_note:
            return None
        found = matching_options(self.named_clicks[0], self._click_options)
        if len(found) == 1 and self._offered_choices and found[0] not in self._offered_choices:
            return ()  # A replacement is not a choice the user was offered.
        return tuple({(option.kind, navigation_url(option.target) if option.kind == "link" else index): option
                      for index, option in enumerate(found)}.values())

    def is_named_link(self, url: str) -> bool:
        found = self.click_matches()
        return (
            not (self._followup_page and self._followup_reply)
            and found is not None and len(found) == 1 and found[0].kind == "link" and url in self._shown
            and navigation_url(url) == navigation_url(found[0].target) and same_site(self._page_url, url)
        )

    def named_box_refusal(self, url: str, target: str) -> str:
        """Allow a click on the one box the user named. Returns why not when their name means something else."""
        found = self.click_matches()
        if self._followup_page and (
            self._followup_reply or not found or len(found) != 1 or url != self._followup_page
            or found[0].kind != "box"
            or (self._followup_tick and _checkbox_states().get(found[0].target) is not False)
        ):
            return self._followup_reply or "That isn't the one the user named."
        if not found or navigation_url(url) != navigation_url(self._page_url) or (
            self.local_edit_key(url, "click", target, None) or found[0].kind == "button" and len(found) == 1
        ):
            return ""
        if len(found) > 1:
            return LINK_CLICK_MANY
        if found[0].kind == "box" and target == f"#{found[0].target}":
            self._local_actions.add((navigation_url(url), "click", target, None))
            return ""
        return "That isn't the one the user named."

    def local_edit_key(self, url: str, kind: str, target: str, value: str | None) -> _EditKey | None:
        page = navigation_url(url)
        if not page or page != navigation_url(self._page_url):
            return None
        visit = next((obs for obs in reversed(self.page_acquisitions) if obs.tool == "browser_open" and obs.final_url), None)
        requested = navigation_url(visit.requested_url) if visit and navigation_url(visit.final_url or "") == page else page
        key = page, kind, target, value
        for origin in (requested, "", *self._followed_positions):
            candidate = origin, kind, target, value
            if key not in self._local_actions and candidate in self._local_actions:
                if candidate in self._saved_details:
                    return None  # Local details stay bound to the exact user-named page.
                self._local_actions.remove(candidate)
                self._local_actions.add(key)
        return key if key in self._local_actions else None

    def untried_edit(self) -> tuple[str, dict[str, str]] | None:
        """HEA-663: the next exact edit the user named for the page now open, if nothing has tried it yet.

        With no page open, it's opening the page, when the user gave one address."""
        if self.handoff or self.failure or self.edit_refused or self.signed_in_profile:
            return None
        if self._followup_page and not self._followup_reply:
            matches = self.click_matches() or ()
            if len(matches) == 1:
                option = matches[0]
                if option.kind == "link" and same_site(self._page_url, option.target):
                    # The runner confirms its link listing before the tool executes.
                    return "browser_open", {"url": option.target}
                if option.kind != "link" and option.target:
                    return "browser_click", {"target": f"#{option.target}"}
        if self.named_control_target and not self.named_control_tried:
            return "browser_click", {"target": self.named_control_target}
        if not self._page_url:
            page = self._edit_order[0][0] if self._edit_order and not self._saved_details else ""
            return ("browser_open", {"url": page}) if page and not self.page_acquisitions and self._user_urls == {page} else None
        tried = {key[1:] for key in self.edits}
        last = max((index for index, request in enumerate(self._edit_order) if request[1:] in tried), default=-1)
        if last + 1 >= len(self._edit_order):
            return None
        request = self._edit_order[last + 1]
        _, kind, target, value = request
        if request in self._saved_details or self.local_edit_key(self._page_url, kind, target, value) is None:
            return None
        return f"browser_{kind}", {"target": target} | ({"value": value} if value is not None else {})

    def edit_target_named(self, kind: str) -> bool:
        return any(action == kind for _, action, _, _ in self._local_actions)

    def has_saved_detail_draft(self, url: str) -> bool:
        """Whether the user named only supported saved-detail edits on this page."""
        page = navigation_url(url)
        return bool(self._saved_details) and not self._follow_intent and all(
            request[0] == page and self._saved_details.get(request) in _SAVED_FILL_FIELDS
            for request in self._local_actions
        )

    def resolve_local_fill(self, key: _EditKey, value: str) -> str | None:
        """Resolve a user-named local detail after the page and control have been verified."""
        if not (detail := self._saved_details.get(key)):
            return value
        if detail not in _SAVED_FILL_FIELDS:
            return None

        from hearth_nb.preference_turn import active_preference_memory
        from hearth_nb.secret_redaction import redact_credentials

        # Only the authorized store bound to this turn may supply a saved detail.
        # Fail closed when preference memory is unavailable (opted out or flag-off).
        memory = active_preference_memory()
        if memory is None:
            return None
        fact = memory.get_preference(detail)
        if not fact or redact_credentials(fact.value) != fact.value:
            return None
        self._filled_details.append(fact.value)
        self._fill_values += (fact.value.casefold(),)
        return fact.value

    def mask_filled(self, text: str) -> str:
        """Mask values already typed into the page, for what the model reads back."""
        return mask_values(text, chain(self._filled_details, (
            value or "" for (_, kind, _, value), done in self.edits.items() if done and kind == "fill"
        )))

    def mask_reply(self, text: str) -> str:
        """Mask typed and requested fill values in the reply the user sees and traces keep."""
        return mask_values(self.mask_filled(text), self._fill_values)

    def note_local_action(self, key: _EditKey) -> None:
        self.edits[key] = True
        if (found := self.click_matches()) and len(found) == 1 and found[0].kind == "box" and key[2] == f"#{found[0].target}":
            self.named_clicks = self.named_clicks[1:]
        self.completed_actions.append("Filled a field locally" if key[1] == "fill" else "Changed a selection locally")

    def permits_form_edit(self, url: str, *, exclusion: str = "", advancing: bool = False) -> bool:
        page = navigation_url(url)
        constraints = self._form_constraints if advancing else _FORM_ADVANCE_STOP.sub("", self._form_constraints)
        return bool(self.form_source and not _PROHIBITION.search(_without_form_exclusion(constraints, exclusion)) and page
                    and page == navigation_url(self._page_url) and page in self._user_urls)

    def form_problem(self, target: str, problem: str, *, uncertain: bool = False, field: str = "") -> str:
        if uncertain:
            self.form_values.pop((self._page_url, field or target), None)
        self.form_problems[target] = problem
        return f"TOOL_ERROR: {problem}"

    def note_form_value(self, target: str, label: str, actual: str, *, field: str = "", exclusion: str = "") -> None:
        self._form_constraints = _without_form_exclusion(self._form_constraints, exclusion)
        self.form_problems.pop(target, None)
        self.form_values[self._page_url, field or target] = f"- {label or 'Field'}: {actual or '[redacted]'}"

    def form_summary(self) -> str:
        if not (self.form_values or self.form_problems):
            return ""
        from hearth_nb.browser.form_controls import NEED_YEAR, mentions_yearless_date

        fields = "\n".join(self.form_values.values())
        edits = f"Verified form fields:\n{fields}\n\nNo form was submitted." if fields else ""
        problems = "\n".join(dict.fromkeys(self.form_problems.values()))
        if fields and NEED_YEAR not in problems and mentions_yearless_date(self.form_source):
            problems = "\n".join(filter(None, (problems, NEED_YEAR)))
        return "\n\n".join(part for part in (edits, problems) if part)

    def _failure_details(self, *, origin_only: bool = False) -> str:
        unresolved = self.unresolved_open_failures
        display_counts = Counter()
        if unresolved and not origin_only:
            # One identity per display URL, including earlier failures and successful acquisitions.
            displays = set(unresolved.items())
            for obs in self.page_acquisitions:
                if obs.tool not in {"browser_open", "browser_read"}:
                    continue
                url = obs.final_url
                if not url and obs.tool == "browser_open" and obs.outcome == "failed":
                    url = obs.requested_url
                if url:
                    displays.add((navigation_url(url), safe_browser_url(url)))
            display_counts.update(url for _, url in displays)
        failures = []
        for number, (normalized, url) in enumerate(unresolved.items(), start=1):
            page = self._reply_url(normalized if origin_only else url, origin_only=origin_only)
            if origin_only or not page or display_counts[url] > 1:
                label = f"page {number} (ref {_page_reference(normalized)})"
                connector = "on" if origin_only else "at"
                page = f"{label} {connector} {page}" if page else label
            failures.append(" ".join(filter(None, (
                f"I could not open {page}.", self.open_failure_reasons.get(normalized),
            ))))
        if self.unavailable_pages:
            failures.append(PAGE_UNAVAILABLE)
        if self.failure:
            failures.append(self.failure)
        return "\n".join(failures)

    def progress(self, *, origin_only: bool = False) -> str:
        opened = dict.fromkeys(
            self._reply_url(url, origin_only=origin_only) or f"page (ref {_page_reference(navigation_url(url) or url)})"
            for obs in self.page_acquisitions if obs.tool == "browser_open" and (url := obs.final_url)
        )
        steps = [*(f"Opened {url}" for url in opened), *self.completed_actions]
        return "Completed steps:\n" + ("\n".join(f"- {step}" for step in steps) or "- None yet")

    def _url_contains_fill_value(self, url: str) -> bool:
        if not self._fill_values:
            return False
        for _ in range(_MAX_URL_DECODE_PASSES):
            folded = url.casefold()
            form_decoded = folded.replace("+", " ")
            if any(value in folded or value in form_decoded for value in self._fill_values):
                return True
            decoded = unquote(url)
            if decoded == url:
                return False
            url = decoded
        # If decoding has not settled within the bound, suppress the URL component.
        return True

    def _reply_url(self, url: str, *, origin_only: bool = False) -> str:
        page = handoff_url(url, origin_only=origin_only)
        return "" if self._url_contains_fill_value(page) else page

    def _fill_value_in_reply_urls(self, stopped_url: str = "") -> bool:
        if not self._fill_values:
            return False
        unresolved = self.unresolved_open_failures
        # Check the original requests as well as normalized and display URLs, which can omit fragments or path segments.
        acquired_urls = (
            url for obs in self.page_acquisitions
            if (obs.tool == "browser_open" and obs.final_url)
            or (obs.outcome == "failed" and navigation_url(obs.requested_url) in unresolved)
            for url in (obs.requested_url, obs.final_url) if url
        )
        return any(
            self._url_contains_fill_value(url) or self._url_contains_fill_value(safe_browser_url(url))
            for url in chain(unresolved, unresolved.values(), acquired_urls, (stopped_url,))
        )

    @property
    def reading(self) -> bool:
        """The user only asked to read (HEA-628). Their own account pages keep the full stop."""
        return not (self.edits_requested or self.signed_in_profile
                    or WALL_REQUEST.search(_INTENT_ADDRESS.sub(" ", self.request)))

    def stop(self, url: str, manual_step: str, *, origin_only: bool = False) -> str:
        if not self.handoff:
            self._handoff_page = url
            if manual_step in SIGN_IN_STEPS or manual_step == UNCLEAR_STEP:
                self.takeover_url, self.takeover_step = url, manual_step
            origin_only = (origin_only or self._fill_requested or self._fill_value_in_reply_urls(url)
                           or (self.signed_in_profile and (manual_step in SIGN_IN_STEPS or manual_step == ACCOUNT_CHANGE)))
            prepared = "\n".join(f"- {'fill' if kind == 'fill' else 'select'} {target}"
                                 for (_, kind, target, _), done in self.edits.items() if done)
            progress = self.progress(origin_only=origin_only)
            if failures := self._failure_details(origin_only=origin_only):
                progress = f"{failures}\n\n{progress}"
            self.handoff = manual_handoff(
                self._reply_url(url, origin_only=origin_only), manual_step, progress, prepared,
                signed_in_profile=self.signed_in_profile,
            )
        return self.handoff

    def unmade_edits_note(self, content: str | None) -> str | None:
        """HEA-663: when the user left an edit to the model's judgment, keep its answer and say what wasn't done.

        None means the answer can't be kept. Empty means it already says so."""
        left = [request for request in self._local_actions if not self.edits.get(request)]
        claimed = any(_CLAIMED_EDIT.search(part) and not _NEGATED.search(part) for part in re.split(r"[.!?]\s|\n", content or ""))
        if (
            not self._conditional or not left or not (content or "").strip() or claimed
            or self.handoff or self.failure or self.edit_refused or False in self.edits.values()
            or not self._page_url or self._failure_details() or self.form_summary()
        ):
            return None
        clicks, fills = (sorted({target for _, kind, target, _ in left if kind == wanted}) for wanted in ("click", "fill"))
        notes = (f"I did not {verb} {', '.join(targets)}" for verb, targets in (("click", clicks), ("fill", fills)) if targets)
        return "\n".join(f"{note}." for note in notes if not re.search(re.escape(note) + r"(?![\w-])", content, re.IGNORECASE))

    def incomplete_reply(self) -> str:
        if self.handoff:
            return "\n\n".join(filter(None, (self.handoff, self.form_summary())))
        if self._followup_reply:
            return self._followup_reply
        if self._followup_tick and self.completed_actions:
            return "The requested box is checked. No form was submitted."
        origin_only = (self._fill_requested and not self._fill_values) or self._fill_value_in_reply_urls()
        failure = self._failure_details(origin_only=origin_only)
        if not failure and self.tick_requested and not self.completed_actions:
            failure = NAMED_CONTROL_UNAVAILABLE
        if not failure and self.actions_enabled and len(self._local_actions) > sum(self.edits.values()):
            failure = "I did not complete all of the requested browser edits."
        show_progress = failure or (self.form_source and self.completed_actions)
        progress = self.progress(origin_only=origin_only) if show_progress else ""
        return "\n\n".join(filter(None, (failure, progress, self.form_summary())))

    def note_link_listing(self, page_url: str, hrefs: Iterable[str], result: str) -> None:
        if page_url == self._page_url:
            self._pending_listings[result] = tuple(href for href in hrefs if href in self._page_links)

    def confirm_link_listings(self, messages: Iterable[Mapping[str, object]]) -> None:
        """Match complete listing results by their nonce-bearing content."""
        if not self._pending_listings:
            return
        for message in messages:
            if message.get("role") == "tool" and message.get("name") in ("browser_open", "browser_read", "browser_find_links"):
                content = message.get("content")
                if isinstance(content, str) and (listing := self._pending_listings.get(content)) is not None:
                    self._shown.update(listing)
                    self._shown_order = listing
        self._pending_listings.clear()

    def allowed_hosts(self) -> frozenset[str]:
        if self._document_url and self._nav_host:
            return self._user_hosts | {self._nav_host}
        return self._user_hosts

    def user_named_host(self, host: str) -> bool:
        return host in self._user_hosts

    def _may_reach(self, host: str) -> bool:
        """HEA-416: only the user can point the browser at a private address, never a page."""
        return self.user_named_host(host) or host_name_is_public(host)

    def _within_host_cap(self, host: str) -> bool:
        return host in self._opened_hosts or len(self._opened_hosts) < MAX_BROWSER_HOSTS_PER_TURN

    def is_followed_link(self, url: str) -> bool:
        return self._follow_intent and url in self._shown

    def is_site_link(self, url: str) -> bool:
        """HEA-576: a shown link on the site the user named, when they asked for something on it."""
        host = host_from_https_url(navigation_url(self._page_url))
        return (
            self.site_links and not self._follow_intent and not self.signed_in_profile and bool(host)
            and url in self._shown and navigation_url(url) not in self._user_urls
            and site_host(host) in {site_host(named) for named in self._user_hosts}
            and same_site(self._page_url, url) and not self._is_unclear_click(url)
        )

    def _is_unclear_click(self, url: str) -> bool:
        found = self.click_matches() or ()
        return len(found) > 1 and any(
            option.kind == "link" and navigation_url(option.target) == navigation_url(url) for option in found)

    def followed_link_positions(self, url: str) -> tuple[int, ...]:
        if not self.is_followed_link(url) or navigation_url(url) == navigation_url(self._page_url):
            return ()
        positions = [0]
        for index, href in enumerate(self._shown_order):
            if href == url:
                positions.extend((index + 1, index - len(self._shown_order)))
        return tuple(positions)

    def may_open_url(self, url: str, *, method: str = "GET") -> tuple[bool, str | None]:
        normalized = navigation_url(url)
        host = host_from_https_url(normalized)
        if method.upper() != "GET":
            return False, READ_ONLY_NAVIGATION_REFUSAL
        if not host:
            return False, "TOOL_ERROR: browser requires an http(s) URL with a host"
        if not self._may_reach(host):
            return False, "TOOL_ERROR: a page cannot open a private network address"
        if not self._within_host_cap(host):
            return False, "TOOL_ERROR: browser exceeded the per-turn host limit"
        if self._followup_page:
            if (not self.last_page and normalized in self._user_urls) or self.is_named_link(url):
                return True, host
            return False, "TOOL_ERROR: Use the current page and the one choice the user named."
        if self.actions_enabled:
            if normalized in self._user_urls or url == self.last_page:
                return True, host
            if self.is_site_link(url) or self.is_named_link(url):
                return True, host
            if not self.is_followed_link(url):
                return False, "TOOL_ERROR: use a URL the user gave or a link shown for the current page"
            if normalized.startswith("https:") or (
                host in self._user_hosts and host == host_from_https_url(self._page_url)
            ):
                return True, host
            return False, "TOOL_ERROR: following links to other hosts requires https and GET"
        if host in self._user_hosts:
            return True, host
        if normalized.startswith("https:") and (host in self._redirect_hosts or url == self._page_url):
            return True, host
        if not self._follow_intent:
            return False, "TOOL_ERROR: the user did not ask to follow or open a link"
        if url not in self._page_links:
            return False, "TOOL_ERROR: this exact URL is not a link on the page the browser last returned"
        if url not in self._shown:
            return False, "TOOL_ERROR: this link has not been shown on the current page"
        if not normalized.startswith("https:"):
            return False, "TOOL_ERROR: following links to other hosts requires https and GET"
        return True, host

    def refusal_reason(self, url: str) -> str:
        """HEA-594: why ``may_open_url`` refused this page, for the user. Call before the page state clears."""
        normalized = navigation_url(url)
        host = host_from_https_url(normalized)
        if not host:
            return ""
        if self.stay_on_page:
            return LINK_STAY_ON_PAGE
        if not self._may_reach(host):
            return LINK_PRIVATE
        if not self._within_host_cap(host):
            return LINK_HOST_LIMIT
        if not self._page_url:
            return LINK_NOT_NAMED
        may_follow = self._follow_intent or self.site_links
        if url not in self._page_links or (may_follow and url not in self._shown):
            return LINK_NOT_SHOWN
        if normalized.startswith("http:") and (self._follow_intent or self._page_url.startswith("https:")):
            return LINK_INSECURE
        if not same_site(self._page_url, url):
            return LINK_OTHER_SITE
        if self._is_unclear_click(url):
            return LINK_CLICK_MANY
        return LINK_CLICK_UNSURE if "click" in page_actions_requested(self.request) else LINK_NOT_REQUESTED

    def note_open(self, url: str, *, tool: str = "browser_open") -> str | None:
        ok, detail = self.may_open_url(url)
        if not ok:
            return detail
        assert detail is not None
        # Preserve P1's authorization for ordinary redirects. A link-follow chain
        # grants its exact requests without granting future opens on those hosts.
        self._link_navigation = detail not in self._user_hosts and detail not in self._redirect_hosts
        if self._link_navigation and (source := host_from_https_url(self._page_url)) and source != detail:
            log_tool_redirect(tool, source, detail)
        self._opening_named_link = self.is_named_link(url)
        self._site_navigation = bool(self._followup_page) or self._opening_named_link or self.is_site_link(url)
        self.note_page("", ())
        self._nav_url = navigation_url(url)
        return None

    def allow_top_level_request(self, url: str) -> bool:
        normalized = navigation_url(url)
        host = host_from_https_url(normalized)
        if not host or normalized != self._nav_url or not self._within_host_cap(host):
            return False
        self._nav_url = ""
        self._nav_host = host
        self._opened_hosts.add(host)
        if not self._link_navigation and host not in self._user_hosts:
            self._redirect_hosts.add(host)
        self._document_url = normalized
        return True

    def allow_retry(self, url: str) -> bool:
        """Grant one more request for the page already being opened, after it timed out."""
        normalized = navigation_url(url)
        if not normalized or normalized not in {self._nav_url, self._document_url}:
            return False
        self._nav_url = normalized
        return True

    def reopen_in_browser(self, url: str) -> None:
        """HEA-654: let Chromium request the address this open already allowed the reader to request."""
        self._nav_url = navigation_url(url)
        self._document_url = ""

    def allow_redirect_hop(self, from_url: str, to_url: str, *, tool: str = "browser_open") -> bool:
        source = navigation_url(from_url)
        target = navigation_url(to_url)
        src = host_from_https_url(source)
        dst = host_from_https_url(target)
        if not src or source != self._document_url or self._nav_url:
            return False
        if not dst or not self._within_host_cap(dst):
            return False
        if not self._may_reach(dst):
            self.open_failure = LINK_PRIVATE
            return False
        if target.startswith("http:") and (source.startswith("https:") or dst not in self._user_hosts):
            return False
        if self._site_navigation and not same_site(source, target):
            self.open_failure = LINK_OTHER_SITE  # The user asked about this site, not where its links lead.
            return False
        if dst != src and dst not in self._user_hosts:
            log_tool_redirect(tool, src, dst)
        self._nav_url = target
        return True

    def is_fragment_navigation(self, before: str, after: str) -> bool:
        return (
            bool(self._nav_url)
            and navigation_url(before) == self._nav_url == navigation_url(after)
            and before.partition("#")[1:] != after.partition("#")[1:]
        )

    @staticmethod
    def note_redirect_chain(urls: list[str]) -> bool:
        """Each goto must produce a single request. Redirects are followed by open_url."""
        return len(urls) == 1 and bool(urls[0])

    def finish_open(self, *, success: bool, preserve_page: bool = False) -> None:
        self._nav_url = ""
        self._link_navigation = False
        if success and self._opening_named_link:
            self.named_clicks = self.named_clicks[1:]  # One name, one click.
        self._opening_named_link = False
        if not success:
            self._document_url = ""
            self._nav_host = None
            if preserve_page:
                # Drop cached page links so a later browser_read cannot re-register
                # links from a refused navigation. Keep the page URL and local-edit binding.
                self._page_links = frozenset()
                self._clear_link_grants()
            else:
                self.note_page("", ())

    def may_request_host(self, host: str) -> bool:
        try:
            label = normalize_egress_host(_idna_host(host))
        except UnicodeError:
            return False
        return bool(label) and label in self.allowed_hosts()
