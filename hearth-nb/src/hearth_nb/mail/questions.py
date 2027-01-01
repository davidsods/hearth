"""HEA-611: answer "check my email", "did the bank email me?" and "find the email about the boiler" by looking in the mailbox.
HEA-625 adds "what did Dana send?", "read the email from Dana" and "summarize my inbox", which the model sometimes answered with invented emails.

HEA-647 adds "... and what should I reply?" (``reply_idea``).
HEA-771 can flag suspicious mail and stop action follow-ups before URL prefetch.

Read-only, and answered in code: the senders, subjects and dates in a reply are the ones that were found. The model's own mail tools stay as they are for other requests.
"""

from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from hearth_nb import connection_scopes
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.flags import flag_env_value
from hearth_nb.google.flags import nb_google_connect_enabled
from hearth_nb.mail import reply_idea, runtime
from hearth_nb.mail.flags import nb_mail_read_enabled
from hearth_nb.relationship_context import _NOT_A_NAME, _clean, _day, _join, _when
from hearth_nb.reminders.runtime import default_user_timezone
from hearth_nb.scheduled_tasks.guard import scheduled_run_active

if TYPE_CHECKING:
    from hearth_nb.turn.context import TurnContext

logger = logging.getLogger(__name__)

TOOL_NAME = "mail_questions"
_INBOX_LIMIT = 50
_SEARCH_LIMIT = 100
_GMAIL_LIMIT = 20
_SHOWN = 6
_TEXT_LIMIT = 1500
_SCAM_FLAG = "HEARTH_NB_MAIL_SCAM_FLAGS_ENABLED"
_SCAM_WARNING = (
    "I flagged a message in the recent inbox summary as a likely scam. "
    "I didn't open links, make payments, sign in, or reply."
)
_SCAM_FOLLOWUP = re.compile(
    r"^(?:(?:can|could|would|will) you (?:please )?)?"
    r"(?:(?:take care of|handle|deal with|act on|reply to|respond to|follow the instructions in) "
    r"(?:it|(?:that|the|this|flagged) (?:flagged )?(?:e-?mail|message))\b"
    r"|do (?:it|what (?:it|the (?:e-?mail|message)) says)\b"
    r"|(?:open|click|follow|visit) (?:it|(?:on )?(?:that|the|this) link)\b"
    r"|(?:pay|wire|transfer|sign[ -]?in|log[ -]?in|verify|send|forward|draft)\b.*"
    r"\b(?:it|that|the (?:e-?mail|message|link|invoice|bill))\b)",
    re.IGNORECASE,
)
# Keep only an expiry per conversation. Mail summaries are deliberately absent from model history.
_SCAM_SUMMARY_TTL = 300
_SCAM_SUMMARY_LIMIT = 128
_recent_scam_summaries: OrderedDict[tuple[str, str, str, str | None], float] = OrderedDict()
_UNDATED = datetime(1970, 1, 1, tzinfo=timezone.utc)  # a message without a readable date is still shown

# --- What was asked -----------------------------------------------------------------------------------------------------------------------------

_MAIL = r"(?:e-?mails?|mail|inbox)"
_SPAN = r"(?:,? (?P<span>today|yesterday|this morning|this afternoon|tonight|this week|this month|(?:in |over |from )?the (?:last|past) (?:week|month|day|(?P<n>\d{1,2}) days)|lately|recently|yet|so far|already))?"
_WHO = r"(?P<who>[^?!:;,]{1,60}?)"
_ABOUT = r"(?: (?:about|regarding) (?P<topic>[^?!:;]{2,80}?))?"
_THING = r"(?: (?:(?:about|regarding) (?P<topic>[^?!:;]{2,80}?)|(?P<thing>(?:the|that|those|a|an|my|any|some) [^?!:;]{2,80}?)))?"
_ASKS = tuple((kind, re.compile(pattern + _SPAN, re.IGNORECASE)) for kind, pattern in (
    ("unread", rf"check (?:my |the )?{_MAIL}"),
    ("unread", rf"(?:(?:do i have |have i got |are there |is there |did i get |got |show me )(?:any |my |some )?|any |my )(?:new|unread) {_MAIL}"),
    ("latest", rf"(?:did|has|have) (?:anyone|anybody|someone|somebody) (?:e-?mail(?:ed)?|written to|write to|write) me"),
    ("latest", r"who (?:has |have )?(?:just )?e-?mailed me"),
    ("latest", rf"(?:did|have) i (?:get|got|received?|had) any {_MAIL}"),
    ("from", rf"(?:did|has|have) {_WHO} (?:ever |already |just )?(?:e-?mail(?:ed)?|written to|write to|write|wrote) me(?P<back> back)?{_THING}"),
    # The model has a tool for this one, but it once answered with an invented email instead of using it.
    ("from", rf"(?:(?:do i have|have i (?:got|had|received)|did i (?:get|receive)|are there|is there|got) )?(?:any|an) (?:new |unread |recent )?e-?mails? from {_WHO}{_ABOUT}"),
    ("from", rf"when did {_WHO} last e-?mail me"),
    ("from", rf"(?:did|has|have) {_WHO} (?:ever |already |just )?(?:(?P<reply>repl(?:y|ied)|respond(?:ed)?) to|(?P<answer>answer(?:ed)?)) my (?:last )?e-?mails?{_ABOUT}"),
    ("find", rf"(?:find|look for|search for|look up|show me|where(?:'s| is| are)|pull up) (?:me )?(?:the |that |an |any |my |all )?(?:last |latest )?e-?mails?(?: from {_WHO})?{_ABOUT}"),
    ("read", rf"what (?:did|has|have) {_WHO} (?:just |last )?(?:(?:send|sent)(?: me)?|e-?mail(?:ed)? me|(?:write|written)(?: to)? me){_ABOUT}"),
    ("read", rf"(?:read|open|summari[sz]e)(?: me)? (?:the |that |my |an? )?(?:new |last |latest |newest |most recent )?e-?mail from {_WHO}{_ABOUT}"),
    ("read latest", r"(?:read|open|summari[sz]e)(?: me)? (?:my |the )(?:last|latest|newest|most recent) e-?mail"),
    ("latest", r"(?:summari[sz]e|(?:give me )?a summary of|what(?:'s| is)(?: new)? in|show me|read|open|go through) (?:(?:my |the )?(?:e-?mail |mail )?inbox|my (?:recent |latest |new )?(?:e-?mails?|mail))"),
))
_OPENING = re.compile(r"^(?:(?:hey|hi|ok|okay|so|and|please)[, ]+|(?:can|could|would|will) you (?:please )?(?=check|find|look|search|show|pull|read|open|summari|give|go))+", re.IGNORECASE)
_VAGUE = frozenset({"anyone", "anybody", "someone", "somebody"})


@dataclass(frozen=True)
class Ask:
    kind: str  # unread, latest or search
    who: str = ""
    topic: str = ""
    span: str = ""
    days: int = 0
    reply: bool = False  # whether they answered, not only wrote
    read: bool = False  # the text of the newest one is wanted too
    advise: bool = False  # and a reply to it


def _plain(text: str) -> str:
    text = re.sub(r"[ ,]*(?:please|for me|thanks)?[ ?!.]*$", "", " ".join((text or "").replace("’", "'").split()), flags=re.IGNORECASE)
    return _OPENING.sub("", text)


def _bare(phrase: str) -> str:
    return re.sub(r"^(?:the|my|our|a|an)\s+", "", phrase.strip(" \"'“”"), flags=re.IGNORECASE)


def parse(text: str) -> Ask | None:
    """The question, or None. Only a whole question counts, so a longer or mixed request goes to the model as before."""
    text = _plain(text)
    if not text or len(text) > 200 or "\n" in text:
        return None
    text, advise = reply_idea.split_request(text)
    ask = _question(text)
    if ask is None or not advise:
        return ask
    # A reply answers one email, so a question about the whole inbox stays with the model.
    return replace(ask, read=True, advise=True) if ask.kind == "search" or ask.read else None


def _question(text: str) -> Ask | None:
    for kind, pattern in _ASKS:
        if not (match := pattern.fullmatch(text)):
            continue
        parts = match.groupdict()
        span = re.sub(r"^(?:in|over|from) ", "", (parts["span"] or "").lower())
        ask = Ask(kind, span=span, days=int(parts["n"] or 0))
        if kind in {"unread", "latest"}:
            return ask
        if kind == "read latest":
            return replace(ask, kind="latest", read=True)
        who, topic = _bare(parts.get("who") or ""), _bare(re.sub(r" or (?:something|anything|whatever)\b.*$", "", parts.get("topic") or parts.get("thing") or "", flags=re.IGNORECASE))
        if " and " in f" {(parts.get('thing') or '').lower()} ":  # "email me the photos and book the hotel"
            return None
        if re.search(r",| and (?:what|how|when|where|who|why|should|can|could|tell|let|give|help|then|draft|write|reply|add|book|remind|send|forward)\b", topic, re.IGNORECASE):
            return None  # "about dinner, and what should I reply?"
        first = who.split()[0].lower() if who else ""
        if who and (first in _NOT_A_NAME | _VAGUE or first == "you" or len(who.split()) > 5 or " and " in f" {who.lower()} " or not _words(who)):
            return None
        if topic and not _words(topic) or not who and not topic:
            return None
        return Ask("search", who, topic, span, ask.days, bool(parts.get("back") or parts.get("reply") or parts.get("answer")), kind == "read")
    return None


_RECEIVED = re.compile(
    r"^(?:did|has|have|had|when did|when was|why did|what did)\b.*\b(?:e-?mail(?:ed)?|write|wrote|written|sen[dt])(?: to)? (?:me|us)\b"
    r"|^(?:did|has|have) .+ (?:repl(?:y|ied)|respond(?:ed)?|answer(?:ed)?)(?: to)? my e-?mail",
    re.IGNORECASE,
)


def about_received_mail(text: str) -> bool:
    """A question about what someone else sent the user, such as "did the bank ever email me about this?"."""
    text = _plain(text)
    return bool(_RECEIVED.search(text)) and not re.match(r"(?:did|have|had|when did|why did|what did) you\b", text, re.IGNORECASE)


# --- Looking ------------------------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    sender: str
    subject: str
    when: datetime
    unread: bool
    source: str
    message_id: str = ""
    text: str = ""
    scam_reason: str = ""


def _words(phrase: str) -> list[str]:
    return re.findall(r"[^\W_]+", phrase.casefold())


def _has(phrase: str, text: str) -> bool:
    """Every word starts a word in the text, so "Ann" isn't found in "Joanna"."""
    return all(re.search(rf"(?<![^\W_]){re.escape(word)}", text.casefold()) for word in _words(phrase))


def _window(ask: Ask, now: datetime) -> tuple[datetime | None, datetime | None]:
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if ask.span in {"today", "this morning", "this afternoon", "tonight"}:
        return midnight, None
    if ask.span == "yesterday":
        return midnight - timedelta(days=1), midnight
    if ask.days or "week" in ask.span or "month" in ask.span or ask.span.endswith(" day"):
        return now - timedelta(days=ask.days or (7 if "week" in ask.span else 30 if "month" in ask.span else 1)), None
    return None, None


def _mail(ask: Ask, tz: ZoneInfo, missed: list[str]) -> list[Row]:
    if ask.kind == "search":
        # Mail looks for one piece of text, so it gets the longest word and the rest is checked here.
        result = runtime.search_mail(
            sender=max(_words(ask.who), key=len, default=""), subject="" if ask.who else max(_words(ask.topic), key=len, default=""), limit=_SEARCH_LIMIT,
        )
        limit = _SEARCH_LIMIT
    else:
        result, limit = runtime.list_recent_mail(limit=_INBOX_LIMIT), _INBOX_LIMIT
    if result.permission != "granted":
        missed.append("Mail (permission missing)" if result.permission == "denied" else "Mail (not available)")
        return []
    if len(result.messages) >= limit:
        missed.append(f"Mail beyond the first {limit} messages")
    return [Row(one.sender, one.subject, when, one.read is False, "Mail", one.message_id) for one in result.messages for when in [_when(one.date, tz) or _UNDATED]]


def _gmail(ask: Ask, tz: ZoneInfo, missed: list[str]) -> list[Row]:
    from hearth_nb.google.api import list_gmail_recent

    if ask.kind == "search":
        query = f"from:({' '.join(_words(ask.who))})" if ask.who else f"subject:({' '.join(_words(ask.topic))})"
        result = list_gmail_recent(limit=_GMAIL_LIMIT, query=query)
    else:
        result = list_gmail_recent(limit=_GMAIL_LIMIT)
    if isinstance(result, str):
        missed.append("Gmail (not connected)")
        return []
    if len(result) >= _GMAIL_LIMIT:
        missed.append(f"Gmail beyond the newest {_GMAIL_LIMIT} messages")
    return [Row(one.sender, one.subject, when, one.unread, "Gmail", one.message_id, one.body) for one in result for when in [_when(one.date, tz) or _UNDATED]]


def look(ask: Ask, tz: ZoneInfo, now: datetime) -> tuple[list[Row], list[str], list[str]]:
    """What was found, newest first, the sources that were read, and what was left out. With a sender and a topic, it is all mail from that sender."""
    since, until = _window(ask, now)
    rows: list[Row] = []
    checked: list[str] = []
    missed: list[str] = []
    readers: tuple[tuple[str, bool, Callable[[Ask, ZoneInfo, list[str]], list[Row]]], ...] = (
        ("Mail", nb_mail_read_enabled(), _mail),
        ("Gmail", nb_google_connect_enabled() and not connection_scopes.enabled(), _gmail),
    )
    for name, on, read in readers:
        if not on:
            continue
        before = len(missed)
        try:
            rows += read(ask, tz, missed)
        except Exception as exc:  # one broken source must not hide the other
            logger.warning("mail_questions source=%s error=%s", name, type(exc).__name__)
            missed.append(f"{name} (couldn't be read)")
        if not any(note.startswith(f"{name} (") for note in missed[before:]):
            checked.append(name)
    found, seen = [], set()
    for one in sorted(rows, key=lambda one: one.when, reverse=True):
        copy = (parseaddr(one.sender)[1].casefold(), one.subject, one.when.replace(second=0, microsecond=0))
        if copy in seen or one.when != _UNDATED and (since and one.when < since or until and one.when >= until):
            continue
        if ask.kind == "search" and not (_has(ask.who, one.sender) if ask.who else _has(ask.topic, one.subject)):
            continue
        seen.add(copy)
        found.append(one)
    # "Sam" means Sam, not Sample Bank, when both have written.
    exact = [one for one in found if set(_words(ask.who)) <= set(_words(one.sender))] if ask.who else []
    return exact or found, checked, missed


def _wanted(ask: Ask, found: list[Row]) -> list[Row]:
    return [one for one in found if _has(ask.topic, one.subject)] if ask.who and ask.topic else found


def _message_text(row: Row) -> str:
    if row.source != "Mail":
        return row.text
    try:
        result = runtime.read_mail_message(message_id=row.message_id)
    except Exception as exc:  # the subject line can still be shown
        logger.warning("mail_questions source=Mail text error=%s", type(exc).__name__)
        return row.text
    return result.messages[0].body if result.permission == "granted" and result.messages else row.text


def _clean_body(text: str) -> str:
    kept, size = [], 0
    for line in filter(None, (_clean(part, 600) for part in text.splitlines())):
        if size + len(line) > _TEXT_LIMIT:
            kept.append("… (the rest is in the email)")
            break
        kept.append(line)
        size += len(line)
    return "\n".join(kept)


def text_of(ask: Ask, found: list[Row]) -> str:
    """The text of the newest match, or "" when it wasn't asked for or can't be read."""
    return _clean_body(_message_text(wanted[0])) if ask.read and (wanted := _wanted(ask, found)) else ""


def _scam_reason(row: Row, body: str) -> str:
    text = " ".join(f"{row.subject} {body}".casefold().split())
    if re.search(r"\b(?:buy|purchase|send|get|need)\b.{0,40}\bgift[ -]?cards?\b", text):
        return "gift-card request"
    if re.search(r"\b(?:verify|confirm|enter|reset|update)\b.{0,45}\b(?:account|credentials|password|login)\b|\b(?:sign|log)[ -]in\b", text) and re.search(r"https?://|\bwww\.", text):
        return "credential verification link"
    if re.search(r"\b(?:pay|wire|transfer|(?:make|send|submit) (?:a |the |your )?payment|payment (?:required|due))\b", text) and re.search(
        r"\b(?:urgently|urgent|immediately|today|right now|final notice|suspend(?:ed|s|ing)?|suspension)\b", text,
    ):
        return "urgent payment request"
    name, address = parseaddr(row.sender)
    # A named bank using an unrelated domain is a cue, not proof of identity.
    bank = re.fullmatch(r"([\w -]+) bank(?: (?:support|security|alerts))?", name.casefold().strip())
    if bank and "@" in address:
        brand = "".join(_words(bank[1]))
        labels = address.rsplit("@", 1)[1].casefold().split(".")[:-1]
        if brand and labels and not any("".join(_words(label)) in {brand, brand + "bank"} for label in labels):
            return "apparent sender impersonation"
    return ""


def _scan_displayed(ask: Ask, found: list[Row]) -> tuple[list[Row], str, bool]:
    wanted = _wanted(ask, found)
    if ask.kind == "unread":
        wanted = [row for row in wanted if row.unread] or wanted
    displayed = wanted[:_SHOWN] if wanted else found[:3]
    reasons = {}
    text = ""
    for row in displayed:
        body = _message_text(row)
        reason = _scam_reason(row, body)
        if reason:
            reasons[row] = reason
        elif ask.read and wanted and row is wanted[0]:
            text = _clean_body(body)
    return [replace(row, scam_reason=reasons[row]) if row in reasons else row for row in found], text, bool(reasons)


# --- The answer ---------------------------------------------------------------------------------------------------------------------------------


def _line(row: Row, now: datetime, *, mark: bool = False) -> str:
    if row.scam_reason:
        day = _day(row.when, now) if row.when != _UNDATED else "No date"
        return f"• {day}, Likely scam: {row.scam_reason} ({row.source})"
    name, address = parseaddr(row.sender)
    sender = _clean(name, 60) or _clean(address, 60) or "unknown sender"
    return f"• {_day(row.when, now) if row.when != _UNDATED else 'No date'}, {sender}: “{_clean(row.subject, 120) or 'no subject'}” ({row.source}{', unread' if mark and row.unread else ''})"


def _count(n: int, kind: str = "") -> str:
    return f"{n} {kind}email{'s' if n != 1 else ''}"


def render(ask: Ask, found: list[Row], checked: list[str], missed: list[str], now: datetime, text: str = "") -> str:
    notes = f"Not checked: {', '.join(missed)}." if missed else ""
    if not checked:
        fix = runtime._mail_denied_copy() if any("permission missing" in note for note in missed) else ""
        return " ".join(filter(None, (f"I couldn't read your mail, so I can't say. {notes}".strip(), fix)))
    where = _join(checked)
    span = f" {ask.span if ask.span in {'today', 'yesterday', 'this morning', 'this afternoon', 'tonight'} else 'from ' + ask.span}" if any(_window(ask, now)) else ""
    if ask.kind == "search":
        what = " ".join(filter(None, (f"from “{_clean(ask.who, 60)}”" if ask.who else "", f"with “{_clean(ask.topic, 80)}” in the subject" if ask.topic else "")))
        theirs = found
        if ask.who and ask.topic:
            found = _wanted(ask, theirs)
        if theirs and not found:
            return "\n".join([f"I found no email {what}{span}. The newest from them:", *(_line(one, now) for one in theirs[:3]), "",
                              " ".join(filter(None, (f"I checked {where}, and only the subject lines, not the text or attachments.", notes)))])
        if not found:
            hint = ("I went by sender names and addresses, so if they write under another name, tell me that one." if ask.who else
                    "I only searched subject lines, not the text of the emails.")
            return " ".join(filter(None, (f"I found no email {what}{span} in {where}.", hint, notes)))
        lines = [f"I found {_count(len(found))} {what}{span}{', newest first' if len(found) > 1 else ''}:", *(_line(one, now) for one in found[:_SHOWN])]
        if ask.reply:
            lines.append("A subject that starts with “Re:” is usually a reply. I can't tell whether the others answer yours.")
    elif ask.kind == "unread" and (unread := [one for one in found if one.unread]):
        found = unread
        lines = [f"You have {_count(len(found), 'unread ')}{span} in your inbox{', newest first' if len(found) > 1 else ''}:", *(_line(one, now) for one in found[:_SHOWN])]
    else:
        if not found:
            return " ".join(filter(None, (f"I found no email{span} in your inbox in {where}.", notes)))
        lead = f"No unread email{span} in your inbox. The latest:" if ask.kind == "unread" else f"The latest email{span} in your inbox:"
        lines = [lead, *(_line(one, now, mark=True) for one in found[:_SHOWN])]
    if len(found) > _SHOWN:
        lines.append(f"And {len(found) - _SHOWN} more.")
    if ask.read and not found[0].scam_reason:
        which = "The newest one" if len(found) > 1 else "It"
        lines += ["", f"{which} says:", *(f"> {line}" for line in text.splitlines())] if text else ["", f"I couldn't read the text of {'the newest one' if len(found) > 1 else 'it'}, only the line above."]
    return "\n".join([*lines, "", " ".join(filter(None, (f"I checked {where}.", notes)))])


# --- The turn -----------------------------------------------------------------------------------------------------------------------------------


def _scam_chat_key(ctx: TurnContext) -> tuple[str, str, str, str | None]:
    return str(ctx.settings.data_dir), ctx.trace_channel, ctx.chat_id, ctx.user_id


def _scam_followup(ctx: TurnContext) -> bool:
    if not flag_env_value(_SCAM_FLAG) or not _SCAM_FOLLOWUP.match(_plain(ctx.user_text)):
        return False
    return _recent_scam_summaries.get(_scam_chat_key(ctx), 0) > time.monotonic()


def should_run(ctx: TurnContext) -> bool:
    from hearth_nb.send_turn import in_media_caption_turn

    if scheduled_run_active() or ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context or in_media_caption_turn():
        return False
    return _scam_followup(ctx) or parse(ctx.user_text) is not None


async def handle_turn(ctx: TurnContext) -> str | None:
    from hearth_nb.memory.bootstrap import private_owner_turn

    ask = parse(ctx.user_text)
    if _scam_followup(ctx) and private_owner_turn(ctx):
        return _SCAM_WARNING
    if ask is None:
        return None
    if not private_owner_turn(ctx):
        return "I only look in mail for this Mac's owner, in our private chat. I haven't checked anything."
    if not nb_mail_read_enabled() and not nb_google_connect_enabled():
        return "Reading mail is turned off, so I haven't checked. Turn on Mail or connect Gmail, then ask again."
    tz = ZoneInfo(default_user_timezone())
    now = datetime.now(tz)
    found, checked, missed = await to_thread_with_context(look, ask, tz, now)
    if flag_env_value(_SCAM_FLAG):
        found, text, flagged = await to_thread_with_context(_scan_displayed, ask, found)
        if ask.kind != "search" and checked:
            key = _scam_chat_key(ctx)
            if flagged:
                _recent_scam_summaries[key] = time.monotonic() + _SCAM_SUMMARY_TTL
                _recent_scam_summaries.move_to_end(key)
                if len(_recent_scam_summaries) > _SCAM_SUMMARY_LIMIT:
                    _recent_scam_summaries.popitem(last=False)
            elif not missed:
                _recent_scam_summaries.pop(key, None)
    else:
        text = await to_thread_with_context(text_of, ask, found)
    if (hook := getattr(ctx, "tracing_hook", None)) is not None:
        mailbox = ("mail_search" if ask.kind == "search" else "mail_list_recent",) if nb_mail_read_enabled() else ()
        for name in (TOOL_NAME, *mailbox, *(("mail_read",) if text else ())):
            hook.record_deterministic_tool(name, status="ok")
    said = render(ask, found, checked, missed, now, text)
    if not ask.advise or not text:
        return said
    newest = _wanted(ask, found)[0]
    if reply_idea.asks_private(newest.subject, text):
        return f"{said}\n\n{reply_idea.PRIVATE}"
    idea = await reply_idea.suggest(ctx.settings, _clean(newest.sender, 60), _clean(newest.subject, 120), text)
    return f"{said}\n\n{reply_idea.render(idea)}"
