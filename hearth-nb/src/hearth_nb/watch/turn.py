"""Fixed phrasings for watch / list watches / stop watching (HEA-88). No model."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from hearth_nb.scheduled_tasks.schedule import (
    ParsedJob,
    ScheduleClarify,
    parse_scheduled_request,
    schedule_request_start,
)
from hearth_nb.watch.privacy import PAGE_URL, redact_watch_text, watch_url_label
from hearth_nb.watch.service import (
    CREDENTIAL_URL_MESSAGE,
    MIN_INTERVAL_MIN,
    WatchArgs,
    describe,
    get_watch_service,
    watch_cadence,
    watch_page_enabled,
)

_LIST = re.compile(
    r"(?:please )?(?:(?:list|show)(?: me)?(?: all)?(?: my| the)?(?: page)? watch(?:es|ed pages)"
    r"|what (?:pages )?are you watching)[ .?!]*",
    re.I,
)
_STOP = re.compile(r"(?:please )?(?:stop (?:watching|monitoring)|unwatch)\s+(.+?)[ .!?]*", re.I)
_LEAD = re.compile(
    r"(?:(?:hey|ok|please|can you|could you|would you),? )*"
    r"(?:(?P<watch>watch|monitor|keep an eye on|keep tabs on|start (?:watching|monitoring)"
    r"|(?:create|set up|add|start)(?: me)?(?: a)?(?: new)?(?P<page> (?:web ?)?page)? watch(?: on| for)?)\b"
    r"|(?P<check>check(?: on)?)\b"
    r"|(?:(?P<ask>tell me|let me know)|(?:alert|notify) me)\b"
    r"(?:[\s,:]+(?P<channel>(?:on|via|in|by)\s+telegram|(?:on\s+)?here)\b)?"
    r"|(?:message|ping) me\b)",
    re.I,
)
# "Tell me", "let me know", and channel-qualified notifications must name a future event.
_FUTURE = re.compile(
    r"[\s,:]*(?:(?:URL|the|please)\b[\s,:]*)*(?:(?P<if>if)|when(?:ever)?|as soon as|next time)\b", re.I
)
_EVENT = re.compile(
    r"\b(?:changes|updates|goes|drops|falls|rises|gets|becomes|comes|appears|disappears|shows up"
    r"|restocks|vanishes|exceeds)\b",
    re.I,
)
_ASKING_NOW = re.compile(r"\b(?:was|were|did|last|there (?:is|are))\b", re.I)
_EVERY = re.compile(
    r"\b(?:(?:and )?check(?:ing)?(?: it)? )?"
    r"(?:(?:once\s+)?every\s+(\d+)?\s*(sec(?:ond)?|min(?:ute)?|h(?:ou)?r|day)s?"
    r"|once\s+(?:an?|per)\s+(hour|day)|(hourly|daily))\b",
    re.I,
)
_LIMIT = re.compile(
    r"\b(below|under|less than|lower than|above|over|more than|higher than|exceeds?)\s*([$£€])?\s*"
    r"(\d+(?:,\d{3})*(?:\.\d+)?)",
    re.I,
)
_LIMIT_NEGATION = re.compile(r"\b(?:not|never|no\s+longer|\w+n['’]t)\s+"
                             r"(?:(?:yet|currently|go(?:es)?|drops?|falls?|rises?|gets?)\s+)*$", re.I)
_STOCK = re.compile(r"\b(?:in stock|restock(?:s|ed)?|(?:is|becomes) available)\b", re.I)
_NEGATED_STOCK = re.compile(
    r"\b(?:out\s+of\s+stock|(?:not|no\s+longer|isn['’]t|aren['’]t|never)\s+"
    r"(?:(?:yet|currently|back)\s+)?(?:in\s+stock|available))\b", re.I,
)
_CHANGE = re.compile(r"\b(?:chang\w*|updat\w*|(?:is|are|gets?) (?:posted|published))\b", re.I)
_GONE = re.compile(r"\b(?:disappears?|is gone|goes away|removed|no longer|vanishes)\b", re.I)
_SHOWS = re.compile(r"\b(?:appears?|shows? up|says|mentions|contains|is (?:listed|added|posted))\b", re.I)
_PERIODIC_NOTICE = re.compile(
    r"\band (?:tell me|let me know|notify me|alert me) (?:if|when) (?:it|anything|something) (?:changes|updates)\b",
    re.I,
)
_FILLER = re.compile(r"\b(?:url|this|the|that|page|website|site|link|for|me|at|on|and|please)\b|\W", re.I)
_CALENDAR_START = re.compile(r'"[^"]*"|\b(?:every|each|daily(?=\s+at\b))\b', re.I)
_CHECK_CONDITION = re.compile(
    r"\s*(?:(?:URL|this|the|that|page|website|site|link|price|cost|at|on|of)\b[\s,:]*)*"
    r"(?:for\b|(?P<conditional>if\b|whether\b|and (?:tell me|let me know|alert me|notify me) (?:if|when)\b))",
    re.I,
)


def parse_watch_request(text: str, *, scheduled: bool = False) -> tuple[dict[str, Any] | None, str] | None:
    """``(args, reply)``; args None means create nothing and send reply. None: not a watch request."""
    text = text.strip().replace("“", '"').replace("”", '"')
    lead = _LEAD.match(text)
    if lead is None:
        return None
    urls = [u.rstrip(".,);]!?") for u in PAGE_URL.findall(text)]
    rest = PAGE_URL.sub(" URL ", text[lead.end() :])
    seconds = 3600
    # Keep quoted watch targets intact and preserve offsets for removing the cadence.
    cadence_text = re.sub(r'"[^"]*"', lambda match: '"' * len(match[0]), rest)
    every = _EVERY.search(cadence_text)
    if every:
        count, unit, once_unit, word = every.groups()
        unit = (unit or once_unit or {"hourly": "hour", "daily": "day"}[word.lower()]).lower()
        seconds = int(count or 1) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit[0]]
        rest = rest[: every.start()] + rest[every.end() :]
    if lead["check"] and scheduled:
        if not _CHECK_CONDITION.match(rest):
            return None
    elif lead["check"]:
        # A one-off page check belongs to web research. Require an explicit cadence
        # and allow only a bare link or an explicit change notification after it.
        if not every or not urls or _FILLER.sub("", _PERIODIC_NOTICE.sub("", rest)):
            return None
    quoted = re.search(r'"([^"]+)"', rest)
    bare = re.sub(r'"[^"]*"', " ", rest)
    if lead["ask"] or lead["channel"]:
        future = _FUTURE.match(bare)
        if future is None or _ASKING_NOW.search(bare) or (future["if"] and not _EVENT.search(bare)):
            return None
    args: dict[str, Any] = {"interval_minutes": seconds // 60}
    if quoted:
        if _GONE.search(bare):
            args.update(kind="disappears", value=quoted[1])
        elif _SHOWS.search(bare):
            args.update(kind="appears", value=quoted[1])
        else:
            return None
    elif limit := _LIMIT.search(bare):
        if _LIMIT_NEGATION.search(bare[: limit.start()]):
            return None, "I couldn't read that price condition. Try a limit with below or above and a number."
        low = limit[1].lower() in ("below", "under", "less than", "lower than")
        price = bool(limit[2] or re.search(r"\b(?:price|cost)", bare, re.I))
        args.update(kind="below" if low else "above", value=limit[3].replace(",", ""), number_is_price=price)
    elif _NEGATED_STOCK.search(bare):
        return None, "I can watch for a page change. For a stock alert, ask me to watch for restocks."
    elif _STOCK.search(bare):
        args["kind"] = "in_stock"
    elif (lead["check"] and not scheduled) or _CHANGE.search(bare) or (lead["watch"] and not _FILLER.sub("", bare)):
        args["kind"] = "change"
    else:
        return None
    too_often = f"The shortest interval is {MIN_INTERVAL_MIN} minutes, so I did not create a watch."
    if len(urls) == 1:
        if seconds < MIN_INTERVAL_MIN * 60:
            return None, too_often
        return {**args, "url": urls[0]}, ""
    # Without exactly one link, only answer when it is clearly about a web page.
    about_a_page = (
        args["kind"] == "in_stock"
        or args.get("number_is_price")
        or lead["page"]
        or re.search(r"\bthis (?:page|website|site|link)\b", bare, re.I)
    )
    if not about_a_page:
        return None
    if seconds < MIN_INTERVAL_MIN * 60:
        return None, too_often
    return None, "Send me one page link in the same message and I'll watch it."


def parse_scheduled_watch(text: str, timezone: Callable[[], str]) -> tuple[ParsedJob, dict[str, Any]] | str | None:
    """Recognize calendar-style timing before or within a page-watch request."""
    text = text.strip().replace("“", '"').replace("”", '"')
    masked = PAGE_URL.sub(lambda match: "x" * len(match[0]), text)
    for start in _CALENDAR_START.finditer(masked):
        if start[0].startswith('"'):
            continue
        prefix = "every day" if start[0].lower() == "daily" else start[0]
        end = schedule_request_start(prefix + masked[start.end() :])
        if end is None:
            continue
        cut = start.end() + end - len(prefix)
        request = f"{text[: start.start()].rstrip(' ,:')} {text[cut:]}".strip()
        watch = parse_watch_request(request, scheduled=True)
        if watch is None:
            lead = _LEAD.match(request)
            if lead is not None and lead["check"] and PAGE_URL.search(request):
                notice = _CHECK_CONDITION.match(PAGE_URL.sub(" URL ", request[lead.end() :]))
                if notice and notice["conditional"]:
                    return "I couldn't read that page condition. Try a price limit, a stock alert, or quoted text."
            continue
        args, reply = watch
        if args is None:
            return reply
        schedule = parse_scheduled_request(f"{prefix}{text[start.end() : cut]} {request}", timezone())
        if isinstance(schedule, ScheduleClarify):
            return schedule.question
        if isinstance(schedule, ParsedJob):
            return schedule, args
    return None


def validate_watch_args(args: dict[str, Any]) -> WatchArgs | str:
    try:
        return WatchArgs(**args)
    except ValidationError as exc:
        if any(error["type"] == "watch_url_credential" for error in exc.errors(include_input=False)):
            return CREDENTIAL_URL_MESSAGE
        return "I couldn't set that watch. Check the link, the text or number, and use at most 7 days."


def _stop(settings: Any, chat_id: str, target: str) -> str:
    service = get_watch_service(settings)
    rows = service.list_for_chat(chat_id)
    want = target.strip().casefold()
    everything = want in ("all", "everything", "all pages", "all watches")
    if everything or want in ("it", "that", "this", "that page", "this page"):
        found = rows
    elif number := re.fullmatch(r"(?:watch )?#?(\d+)", want):
        found = [r for r in rows if r["id"] == int(number[1])]
    else:
        needle = re.sub(r"^the |(?: page| site)$", "", want).rstrip("/")
        found = [r for r in rows if needle in r["url"].casefold()]
    if not found:
        return f'I\'m not watching anything matching "{redact_watch_text(target)}".'
    if len(found) > 1 and not everything:
        ids = "\n".join(f"#{r['id']} {watch_url_label(r['url'])}" for r in found)
        return f'More than one watch matches. Say "stop watching #number":\n{ids}'
    for row in found:
        service.remove(row["id"])
    return "Stopped watching:\n" + "\n".join(watch_url_label(r["url"]) for r in found)


def user_message_might_be_watch_turn(user_text: str) -> bool:
    from hearth_nb.watch.scheduled import scheduled_watch_request

    if scheduled_watch_request(user_text) is not None:
        return True
    if not watch_page_enabled():
        return False
    text = user_text.strip()
    if _LIST.fullmatch(text):
        return True
    if _STOP.fullmatch(text):
        return True
    from hearth_nb.watch.plain import plain_request

    return parse_watch_request(text) is not None or plain_request(text) is not None


async def try_watch_turn_reply(
    user_text: str, *, settings: Any, chat_id: str, gate: Any = None, user_id: str | None = None,
) -> str | None:
    """Deterministic reply for a watch turn; None leaves the turn to the normal path."""
    if not watch_page_enabled():
        return None
    text = user_text.strip()
    if _LIST.fullmatch(text):
        rows = get_watch_service(settings).list_for_chat(chat_id)
        if not rows:
            return "You have no page watches."
        return "Page watches:\n" + "\n".join(
            f"#{r['id']} {describe(r['kind'], r['value'], bool(r['price']))}, "
            f"{watch_cadence(r['schedule'], r['interval_min'])}: {watch_url_label(r['url'])}"
            for r in rows
        )
    if stop := _STOP.fullmatch(text):
        return _stop(settings, chat_id, stop[1])
    from hearth_nb.watch.plain import plain_request, request_plain_watch

    if (plain := plain_request(text)) is not None:
        return request_plain_watch(plain, settings=settings, gate=gate, chat_id=chat_id, user_id=user_id)
    parsed = parse_watch_request(text)
    if parsed is None:
        return None
    args, reply = parsed
    if args is None:
        return reply
    from hearth_nb.prompts.loader import web_research_enabled_from_env

    if not web_research_enabled_from_env():
        return "Web research is disabled, so I can't watch pages."
    validated = validate_watch_args(args)
    if isinstance(validated, str):
        return validated
    return await get_watch_service(settings).create(chat_id, validated)
