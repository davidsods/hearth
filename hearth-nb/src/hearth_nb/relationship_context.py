"""HEA-544: when did I last talk to someone, what came up, and who do I know in a city.

Read-only. No model is involved: every line of the answer is a dated entry or a quote from one source, so nothing can be made up.
"""

from __future__ import annotations

import html
import logging
import re
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from hearth_nb import connection_scopes, recall
from hearth_nb.calendar_read import CalendarEvent, CalendarQuery, list_events_for_query, nb_calendar_read_enabled
from hearth_nb.contacts.runtime import ContactCard, list_contacts, nb_contacts_enabled
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.flags import flag_env_value
from hearth_nb.google.flags import nb_google_connect_enabled
from hearth_nb.mail.flags import nb_mail_read_enabled
from hearth_nb.mail.runtime import read_mail_message, search_mail
from hearth_nb.meeting_prep import _calendar_text, _event_title, _notebook_backend_readonly
from hearth_nb.notebook.flags import nb_notes_enabled
from hearth_nb.notebook.store import list_active_people, search_notes
from hearth_nb.reminders.runtime import default_user_timezone
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.tools.apple_notes import apple_notes_enabled, scan_apple_notes

if TYPE_CHECKING:
    from hearth_nb.turn.context import TurnContext

logger = logging.getLogger(__name__)

FLAG = "HEARTH_NB_RELATIONSHIP_CONTEXT_ENABLED"
TOOL_NAME = "relationship_context"
_BACK, _AHEAD = timedelta(days=365), timedelta(days=90)
_MAIL_LIMIT = 100
_KEEP_S = 600
_MAX_CHATS = 50
_MAX_NAMES = 15
_TOO_LITTLE = "I'd need a full name or an email address"

# --- What was asked -----------------------------------------------------------------------------------------------------------------------------

_TALK = (
    r"(?P<verb>talk(?:ed)?|spoke|speak|spoken|chat(?:ted)?|met|meet|e-?mail(?:ed)?|hear|heard|see|saw|seen|catch up|caught up|"
    r"(?:was |were |been |be )?in (?:touch|contact)|call(?:ed)?)(?: (?:to|with|from))?"
)
_TAIL = r"(?:,? (?:and )?what (?:did|was|were|have|had) .+)?"
_ASKS = tuple(
    (kind, re.compile(pattern, re.IGNORECASE))
    for kind, pattern in (
        ("last", rf"when (?:did|have|was|were) (?:i|we) last {_TALK} (?P<who>.+?){_TAIL}"),
        ("last", rf"when was the last time (?:that )?(?:i|we)(?:'ve| have)? {_TALK} (?P<who>.+?){_TAIL}"),
        ("last", rf"when was my last (?:conversation|contact|chat|call|e-?mail|meeting|talk) (?:with|from) (?P<who>.+?){_TAIL}"),
        ("last", rf"when did (?P<who>.+?) last (?:e-?mail|write to|write|contact|message) me{_TAIL}"),
        ("last", r"what did (?:i|we) (?:last )?(?:talk about|discuss|speak about|chat about) with (?P<who>.+?)"),
        ("last", r"what did (?P<who>.+?) and i (?:last )?(?:talk about|discuss|speak about|chat about)(?: last)?"),
        ("next", r"what(?:'s| is| do i have) coming up with (?P<who>.+?)"),
        ("next", r"when (?:am i|are we|do i|will i|will we) (?:next )?(?:meet|meeting|see|seeing)(?: with)? (?P<who>.+?)"),
        ("place", r"who(?:m)? do i know (?:(?:who|that) lives? |living |who's |based )?in (?P<who>.+?)"),
        ("place", r"do i know (?:anyone|anybody|someone|people) (?:(?:who|that) lives? |living |based )?in (?P<who>.+?)"),
        ("place", r"(?:which|who) of my (?:contacts|friends) (?:lives? |are |is )in (?P<who>.+?)"),
    )
)
_ENDING = re.compile(r",?\s+(?:last time|lately|recently|please|next|again|in person|the last time (?:i|we) .+)$", re.IGNORECASE)
_OPENING = re.compile(r"^(?:(?:hey|hi|ok|okay|so|and|please)[, ]+|(?:can|could) you (?:tell|remind) me |(?:tell|remind) me |do you know )+", re.IGNORECASE)
_NOT_A_NAME = frozenset(
    "a an the this that these those it its him her them they he she you me us we i everyone everybody anyone anybody someone somebody "
    "people nobody what who when where why how any some all each his their your our".split()
)
_EMAIL = re.compile(r"[^\s@<>(),;:]+@[^\s@<>(),;:]+\.\w+")
_WORD = re.compile(r"[^\W_]+(?:['’-][^\W_]+)*")
_LINKING = frozenset({"from", "at", "of", "in", "with"})
# First names that are also everyday words need the full name before a note or an event counts as being about them.
_EVERYDAY_WORDS = frozenset(
    "april art august bill bishop brook carol chase christian dawn drew faith forest frank grace grant guy harmony heather holly hope hunter iris "
    "ivy jack jade jasmine jean joy june lane lily mark mason may melody miles misty olive pat penny pearl rich robin rose ruby rusty sage sky "
    "sue summer victor will".split()
)


@dataclass(frozen=True)
class Ask:
    kind: str  # last, next or place
    who: str
    topic: str = ""
    unsure: bool = False  # "when did I last see snow" is only for us if that turns out to be a person


def enabled() -> bool:
    return flag_env_value(FLAG)


def parse(text: str) -> Ask | None:
    text = " ".join((text or "").replace("’", "'").split())
    if not text or len(text) > 240:
        return None
    text = _OPENING.sub("", text).rstrip(" ?!.")
    for kind, pattern in _ASKS:
        if not (match := pattern.fullmatch(text)):
            continue
        who = match["who"].strip(" ,\"'")
        while (shorter := _ENDING.sub("", who)) != who:
            who = shorter
        if kind == "place":
            return Ask(kind, who) if " with " not in who and re.fullmatch(r"[^\W\d_][^\d_?!:;@]{1,60}", who) and who.split()[0].lower() not in _NOT_A_NAME | {"my"} else None
        who, _, topic = (part.strip() for part in re.split(r"\s+(about|regarding)\s+", who, maxsplit=1, flags=re.IGNORECASE)) if re.search(r"\s(?:about|regarding)\s", who, re.IGNORECASE) else (who, "", "")
        mine = re.match(r"my\s+", who, re.IGNORECASE)
        if mine:
            who = who[mine.end():]
            who = re.sub(r"^[a-z][a-z-]*\s+(?=[A-Z])", "", who)  # "my friend Maya"
        words = who.split()
        if not words or len(words) > 7 or words[0].lower() in _NOT_A_NAME or re.search(r"[?!:;,]", who) or " and " in f" {who.lower()} ":
            return None
        verb = (match.groupdict().get("verb") or "").lower()
        plain = who == who.lower() and "@" not in who
        return Ask(kind, who, topic, unsure=plain and (bool(mine) or verb in {"see", "saw", "seen", "met", "meet", "call", "called"} or kind == "next"))
    return None


# --- Who that is --------------------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Who:
    name: str
    detail: str = ""  # tells two people with the same first name apart
    emails: tuple[str, ...] = ()
    others: frozenset[str] = frozenset()  # addresses that belong to someone else in Contacts
    first: str = ""  # set only when no one else is known by this first name
    memory: tuple[str, ...] = ()
    known: bool = True
    why: str = ""  # why there is no contact card
    find: frozenset[str] = field(default_factory=frozenset)


def _words(text: str | None) -> list[str]:
    return [word.casefold().replace("’", "'") for word in _WORD.findall(text or "")]


def _clean(text: str | None, limit: int = 160) -> str:
    """One line of someone else's text, safe to quote: no instructions, secrets or markup the reply cleaner would act on."""
    line = " ".join(recall._clean(html.unescape(text or "")).split()).translate(str.maketrans("<>{}“”", "‹›()''"))
    return line if len(line) <= limit else line[:limit].rsplit(" ", 1)[0] + "…"


def _merge(cards: Iterable[ContactCard]) -> list[ContactCard]:
    """One card for a person who is in Contacts twice."""
    kept: list[ContactCard] = []
    for card in cards:
        for i, seen in enumerate(kept):
            same_mail = {e.casefold() for e in seen.emails} & {e.casefold() for e in card.emails}
            if _words(seen.display_name) == _words(card.display_name) and (same_mail or not (seen.company and card.company and seen.company != card.company)):
                kept[i] = replace(
                    seen, company=seen.company or card.company, nickname=seen.nickname or card.nickname,
                    emails=tuple(dict.fromkeys(seen.emails + card.emails)), addresses=tuple(dict.fromkeys(seen.addresses + card.addresses)),
                )
                break
        else:
            kept.append(card)
    return kept


def _remembered(person) -> tuple[str, ...]:
    return tuple(line for line in (_clean(person.relationship), _clean(person.how_you_know)) if line)


def resolve(who: str, cards: Iterable[ContactCard], people: Iterable, *, complete: bool) -> list[Who]:
    """Everyone the words could mean. ``complete`` says whether Contacts could be read, so that a first name is known to be unique."""
    cards, people = _merge(cards), list(people)
    # A person saved in memory as just "Maya" is the one Maya in Contacts, if there is only one.
    firsts = [(_words(card.display_name) or [""])[0] for card in cards]
    attached: dict[int, list] = {}
    loose = []
    for person in people:
        name = _words(person.name)
        same = [i for i, card in enumerate(cards) if _words(card.display_name) == name or (len(name) == 1 and name[0] in {firsts[i], *_words(card.nickname)[:1]})]
        if len(same) == 1:
            attached.setdefault(same[0], []).append(person)
        elif name:
            loose.append(person)
    everyone: list[Who] = []
    for i, card in enumerate(cards):
        others = frozenset(e.casefold() for j, other in enumerate(cards) if j != i for e in other.emails)
        city = re.split(r"[,\n]", card.addresses[0], maxsplit=1)[-1].strip() if card.addresses else ""  # without the street
        everyone.append(Who(
            _clean(card.display_name, 80), _clean(card.company or (card.emails[0] if card.emails else city), 80),
            tuple(e.casefold() for e in card.emails), others, memory=tuple(line for p in attached.get(i, ()) for line in _remembered(p)),
            find=frozenset(_words(" ".join(filter(None, (card.company, *card.addresses))))),
        ))
    names = [frozenset(_words(card.display_name) + _words(card.nickname)) for card in cards]
    nicknames = [_words(card.nickname) for card in cards]
    for person in loose:
        everyone.append(Who(_clean(person.name, 80), _clean(person.relationship, 80), memory=_remembered(person), find=frozenset(_words(person.address))))
        names.append(frozenset(_words(person.name)))
        nicknames.append([])
    counts: dict[str, int] = {}
    for name in names:
        for word in name:
            counts[word] = counts.get(word, 0) + 1
    for i, one in enumerate(everyone):
        first = (_words(one.name) or [""])[0]
        everyone[i] = replace(one, first=first if complete and counts.get(first) == 1 and first not in _EVERYDAY_WORDS else "")

    if _EMAIL.fullmatch(who):
        address = who.casefold()
        return [one for one in everyone if address in one.emails] or [Who(address, emails=(address,), known=False)]
    wanted = _words(who)
    if not wanted:
        return []
    exact = [one for one, nickname in zip(everyone, nicknames, strict=True) if wanted in (nickname, _words(one.name)) and (len(wanted) > 1 or wanted == nickname)]
    if exact:
        return exact
    if found := [one for one, name in zip(everyone, names, strict=True) if name.issuperset(wanted)]:
        return found
    narrowed = [word for word in wanted if word not in _LINKING]  # "Maya from Sample Studio"
    return [one for one, name in zip(everyone, names, strict=True) if narrowed and narrowed[0] in name and (name | one.find).issuperset(narrowed)]


# --- What the sources say -----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Touch:
    when: datetime
    title: str
    quote: str
    source: str
    what: str  # "an email from Maya"
    all_day: bool = False


@dataclass
class Found:
    past: list[Touch] = field(default_factory=list)
    ahead: list[Touch] = field(default_factory=list)
    notes: list[tuple[str, str]] = field(default_factory=list)  # quote, source
    checked: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)


def _when(raw: str, tz: ZoneInfo) -> datetime | None:
    try:
        when = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
    return when.replace(tzinfo=tz) if when.tzinfo is None else when.astimezone(tz)


def _from_them(who: Who, sender: str) -> str | None:
    """The address a message came from if this person sent it, else None."""
    name, address = parseaddr(sender)
    address = address.casefold()
    if address and address in who.emails:
        return address
    words = _words(who.name)
    if who.name == address or address in who.others or len(words) < 2 or not set(words) <= set(_words(name)):
        return None
    return address or name


_SIGN_OFF = re.compile(
    r"(?im)^\s*(?:(?:best|kind|warm)(?: regards| wishes)?|regards|thanks(?: again| so much)?|thank you|cheers|love|sincerely|talk soon|yours|xo+)\s*[,!.]?\s*$"
    r"|^\s*sent from my \w+.*$|^\s*(?:>|-{2,}\s*$|-+ ?original message|on .{5,120} wrote:)"
)
_PLEASANTRY = re.compile(
    r"(?:hi|hey|hello|dear|good (?:morning|afternoon|evening))\b[^.!]{0,30}$|(?:many |big )?(?:thanks|thank you)\b|(?:i )?hope (?:you|this|all)\b"
    r"|(?:it was )?(?:great|good|nice|lovely) (?:to|seeing|talking)\b|agenda$|notes$",
    re.IGNORECASE,
)


def _gist(body: str, *, about: Who | None = None) -> str:
    """The first sentences that say something, or the first one that names the person."""
    body = html.unescape(body)
    if about is None:
        # Stop at a signature or the older messages under a reply.
        body = _SIGN_OFF.split(body, maxsplit=1)[0]
    kept: list[str] = []
    for text in recall._excerpts(body, timing=False):
        text = text.rstrip(":")
        if "://" in text or "www." in text.lower():
            continue
        if about is not None:
            if _names(about, text):
                return _clean(text)
        elif len(text.split()) > 1 and not _PLEASANTRY.match(text):
            if kept and len(" ".join(kept)) + len(text) > 180:
                break
            kept.append(text if text[-1] in ".!…" else f"{text};")
    return _clean(" ".join(kept).rstrip(";"), 200)


def _names(who: Who, text: str) -> bool:
    """Does this text name the person? A first name alone counts only if it is theirs alone and isn't followed by another surname."""
    flat = text.replace("’", "'")
    if len(name := _words(who.name)) > 1 and re.search(r"(?<!\w)" + r"\W+".join(map(re.escape, name)) + r"(?!\w)", flat, re.IGNORECASE):
        return True
    return bool(who.first and re.search(rf"(?<!\w){re.escape(who.first.capitalize())}(?![\w-])(?! [A-Z][a-z]+)", flat))


_TOGETHER = r"(?:with|w/|and|&|\+|call|meet(?:ing)?|see|visit|coffee|breakfast|brunch|lunch|dinner|drinks|chat|catch[- ]?up|1:1|1-1)"


def _shared(who: Who, event: CalendarEvent, title: str) -> bool:
    """Is this event with the person, and not just about them ("Maya's birthday", "buy a gift for Maya")?"""
    for label in (event.organizer, *event.attendees):
        if label and (label.strip().casefold().removeprefix("mailto:") in who.emails or _from_them(who, label if "<" in label else f'"{_plain(label)}" <>')):
            return True
        if label and who.first and _words(label) == [who.first]:
            return True
    if event.all_day:
        return False
    names = [r"\W+".join(map(re.escape, _words(who.name)))] if len(_words(who.name)) > 1 else []
    if who.first:
        names.append(rf"{re.escape(who.first)}(?! (?-i:[A-Z][a-z]))")
    flat = title.replace("’", "'")
    return any(
        re.search(rf"(?<!\w){_TOGETHER}[ :–-]+(?:with )?{name}(?![\w'])", flat, re.IGNORECASE)
        or re.match(rf"{name} (?:and|&|/|x|<>|-|–|\+) ?", flat, re.IGNORECASE)
        for name in names
    )


def _plain(label: str) -> str:
    return re.sub(r'["<>\\]', " ", label)


def _mail(who: Who, found: Found, tz: ZoneInfo, now: datetime) -> None:
    rows, full = {}, False
    searches = [*who.emails[:3], *([who.name] if len(_words(who.name)) > 1 and "@" not in who.name else [])]
    for sender in searches:
        result = search_mail(sender=sender, limit=_MAIL_LIMIT)
        if result.permission != "granted":
            found.missed.append("Mail (permission missing)" if result.permission == "denied" else "Mail (not available)")
            break
        full = full or len(result.messages) >= _MAIL_LIMIT
        rows.update({row.message_id: row for row in result.messages})
    else:
        if not searches:
            found.missed.append(f"Mail ({_TOO_LITTLE})")
            return
        found.checked.append("Mail")
        if full:
            found.missed.append(f"some Mail messages (I stop at {_MAIL_LIMIT})")
    dated = [(when, address, row) for row in rows.values() if (address := _from_them(who, row.sender)) and (when := _when(row.date, tz)) and when <= now + timedelta(hours=1)]
    for i, (when, address, row) in enumerate(sorted(dated, key=lambda one: one[0], reverse=True)[:3]):
        # A search returns headers, or a preview with its lines run together, so read the newest messages themselves.
        read = read_mail_message(message_id=row.message_id).messages if i < 2 else ()
        body = read[0].body if read else row.body or row.snippet
        found.past.append(Touch(when, _clean(row.subject), _gist(body), _cite(who, "Mail", address), f"an email from {who.name}"))


def _cite(who: Who, source: str, address: str) -> str:
    """Anyone can put a name on an email, so an address that isn't on the person's card is shown."""
    return source if address in who.emails else f"{source}, from {_clean(address, 80)}, not an address you have for them"


def _gmail(who: Who, found: Found, tz: ZoneInfo, now: datetime) -> None:
    from hearth_nb.google.api import list_gmail_recent

    terms = [*who.emails[:3], *([f'"{" ".join(_words(who.name))}"'] if len(_words(who.name)) > 1 and "@" not in who.name else [])]
    if not terms:
        found.missed.append(f"Gmail ({_TOO_LITTLE})")
        return
    result = list_gmail_recent(limit=10, query="{" + " ".join(f"from:{term} to:{term}" for term in terms) + "}")
    if isinstance(result, str):
        found.missed.append("Gmail (not connected)")
        return
    found.checked.append("Gmail")
    for row in result:
        when, address = _when(row.date, tz), _from_them(who, row.sender)
        if when is None or when > now + timedelta(hours=1):
            continue
        if address:
            what, source = f"an email from {who.name}", _cite(who, "Gmail", address)
        elif row.sent and any(_from_them(who, one) for one in re.split(r",\s*(?=[^,]*@)", row.to)):
            what, source = f"an email you sent {who.name}", "Gmail, sent by you"
        else:
            continue
        found.past.append(Touch(when, _clean(row.subject), _gist(row.snippet), source, what))


def _calendar(who: Who, found: Found, tz: ZoneInfo, now: datetime) -> None:
    query = CalendarQuery(now - _BACK, now + _AHEAD, "", False)
    result = list_events_for_query(query, include_google=False)
    events = [("Calendar", event) for event in result.events]
    if result.permission == "granted":
        found.checked.append("Calendar")
    else:
        found.missed.append("Calendar (permission missing)" if result.permission == "denied" else "Calendar (not available)")
    if _google():
        from hearth_nb.google.api import list_google_calendar_events

        words = dict.fromkeys([*who.emails[:3], who.first or who.name])
        extra = [list_google_calendar_events(start=query.start_local, end=query.end_local, text=word) for word in words if word]
        if any(isinstance(one, str) for one in extra):
            found.missed.append("Google Calendar (not connected)")
        else:
            found.checked.append("Google Calendar")
            events += [("Google Calendar", event) for one in extra for event in one]
    seen = set()
    for source, event in sorted(events, key=lambda one: one[1].start_local):
        title = _clean(_event_title(event))
        start = event.start_local.replace(tzinfo=tz) if event.start_local.tzinfo is None else event.start_local.astimezone(tz)
        if event.declined or (title, start) in seen or not _shared(who, event, title):
            continue
        seen.add((title, start))
        touch = Touch(start, title, _gist(_calendar_text(event.notes)), source, "a calendar event", event.all_day)
        (found.past if start <= now else found.ahead).append(touch)


def _notes(who: Who, found: Found, data_dir: Path, tz: ZoneInfo) -> None:
    word = who.first or (who.name if len(_words(who.name)) > 1 else "")
    if not word:
        found.missed.append("Notes (a first name alone could be someone else)")
        return
    hits: list[tuple[str, str, str]] = []
    if nb_notes_enabled():
        store = _notebook_backend_readonly(data_dir)
        hits += [(note.updated_at, note.body, "Hearth note") for note in (search_notes(store, word, limit=20) if store else ())]
        found.checked.append("Hearth notes")
    if apple_notes_enabled():
        result = scan_apple_notes(word, limit=20, full_text=True)
        hits += [(row["modified_date"], f"{row['title']}\n{row['text']}", f"Apple Notes, “{_clean(row['title'], 60)}”") for row in result.get("rows", ())]
        if result.get("error"):
            found.missed.append("Apple Notes (couldn't be read)")
        else:
            found.checked.append("Apple Notes")
    for date, body, source in sorted(hits, reverse=True):
        if (quote := _gist(body, about=who)) and quote not in {one for one, _ in found.notes}:
            edited = _when(date, tz)
            found.notes.append((quote, source + (f", edited {_day(edited, datetime.now(tz))}" if edited else "")))
    del found.notes[3:]


def _google() -> bool:
    return nb_google_connect_enabled() and not connection_scopes.enabled()


def collect(who: Who, *, data_dir: Path, tz: ZoneInfo, now: datetime) -> Found:
    found = Found()
    for name, on, read in (
        ("Mail", nb_mail_read_enabled(), lambda: _mail(who, found, tz, now)),
        ("Gmail", _google(), lambda: _gmail(who, found, tz, now)),
        ("Calendar", nb_calendar_read_enabled(), lambda: _calendar(who, found, tz, now)),
        ("Notes", nb_notes_enabled() or apple_notes_enabled(), lambda: _notes(who, found, data_dir, tz)),
    ):
        if not on:
            if name != "Gmail":
                found.missed.append(f"{name} (off)")
            continue
        try:
            read()
        except Exception as exc:  # one broken source must not hide the others
            logger.warning("relationship_context source=%s error=%s", name, type(exc).__name__)
            found.missed.append(f"{name} (couldn't be read)")
    found.past.sort(key=lambda one: one.when, reverse=True)
    found.ahead.sort(key=lambda one: one.when)
    return found


# --- The answer ---------------------------------------------------------------------------------------------------------------------------------


def _day(when: datetime, now: datetime) -> str:
    return f"{when:%a}, {when:%b} {when.day}" + ("" if when.year == now.year else f", {when.year}")


def _ago(when: datetime, now: datetime) -> str:
    days = (now.date() - when.date()).days
    return "today" if days <= 0 else "yesterday" if days == 1 else f"{days} days ago"


def _line(touch: Touch, now: datetime, *, clock: bool = False) -> str:
    at = f" at {touch.when:%I:%M %p}".replace(" 0", " ") if clock and not touch.all_day else ""
    said = f": “{touch.quote}”" if touch.quote else ""
    return f"• {_day(touch.when, now)}{at}, “{touch.title or 'no subject'}”{said} ({touch.source})"


def _join(parts: Iterable[str]) -> str:
    parts = list(dict.fromkeys(parts))
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"


def render(ask: Ask, who: Who, found: Found, now: datetime) -> str:
    label = who.name + (f" ({who.detail})" if who.detail and who.known and who.detail not in who.emails else "")
    lines = []
    upcoming = ["", "Coming up:", *(_line(one, now, clock=True) for one in found.ahead[:3])] if found.ahead else []
    if ask.kind == "next":
        lines.append(f"Next with {label}:" if found.ahead else f"I found nothing coming up with {label} in the next {_AHEAD.days} days.")
        lines += upcoming[2:]
    if found.past:
        last = found.past[0]
        lines.append(f"{'Last' if lines else label + ': the last'} contact I can find was {_ago(last.when, now)}, on {_day(last.when, now)}: {last.what}, “{last.title or 'no subject'}” ({last.source}).")
        if last.what == "a calendar event":
            lines.append("That's what the calendar says. I can't tell whether it went ahead.")
        if ask.kind == "last":
            lines += ["", "What came up:", *(_line(one, now) for one in found.past[:4])]
    elif ask.kind == "last":
        looked = [text for text, on in (("emails from them", {"Mail", "Gmail"} & set(found.checked)), ("past events with them", {"Calendar", "Google Calendar"} & set(found.checked))) if on]
        lines.append(f"{label}: I found no {' and no '.join(looked)}, so I can't say when you last talked." if looked
                     else f"{label}: I couldn't check your mail or calendar, so I can't say when you last talked.")
    if ask.kind == "last":
        lines += upcoming
        if found.notes:
            lines += ["", f"Your notes that mention {who.name}:", *(f"• “{quote}” ({source})" for quote, source in found.notes)]
        if who.memory:
            lines += ["", f"What you've told me: {'; '.join(who.memory)} (Hearth memory)"]
    if ask.topic:
        lines += ["", f"This covers any contact, not only about {_clean(ask.topic, 80)}."]
    if not who.known:
        why = who.why or f"{who.name} isn't in Contacts"
        lines += ["", f"{why}, so I matched that {'address' if '@' in who.name else 'name'} exactly."]
    limits = [f"I checked {_join(found.checked)}."] if found.checked else []
    if found.missed:
        limits.append(f"Not checked: {', '.join(dict.fromkeys(found.missed))}.")
    unseen = "calls or texts" if "Gmail" in found.checked and "Mail" not in found.checked else "calls, texts or mail you sent from the Mail app"
    limits.append(f"Calendar goes back a year. I can't see {unseen}." if "Calendar" in found.checked else f"I can't see {unseen}.")
    return "\n".join([*lines, "", " ".join(limits)])


def _lives_in(place: str, address: str) -> bool:
    """City or state as its own part of the address, so "12 Seattle St, Portland" isn't in Seattle."""
    def flat(part: str) -> str:
        return re.sub(r"\s+\d[\d-]{3,}$", "", " ".join(part.split())).casefold()

    parts = {flat(part) for part in re.split(r"[,\n]", address)}
    return all(flat(part) in parts for part in place.split(","))


def _place(ask: Ask, cards: Iterable[ContactCard], people: Iterable, problems: list[str]) -> str:
    rows: dict[str, str] = {}
    for card in _merge(cards):
        if any(_lives_in(ask.who, address) for address in card.addresses):
            rows[f"{_clean(card.display_name, 80)}" + (f", {_clean(card.company, 80)}" if card.company else "")] = "Contacts"
    named = {tuple(_words(row.split(",")[0])) for row in rows}
    for person in people:
        if person.address and _lives_in(ask.who, person.address) and tuple(_words(person.name)) not in named:
            rows[_clean(person.name, 80) + (f", {_clean(person.relationship, 80)}" if person.relationship else "")] = "Hearth memory"
    place = _clean(ask.who, 60)
    if rows:
        listed = sorted(rows.items())
        lines = [f"People you know with an address in {place}:", *(f"• {row} ({source})" for row, source in listed[:_MAX_NAMES])]
        if len(listed) > _MAX_NAMES:
            lines.append(f"and {len(listed) - _MAX_NAMES} more.")
    else:
        lines = [f"I found no one with an address in {place}."]
    checked = _join([*([] if problems else ["Contacts"]), "Hearth memory"])
    lines += ["", f"I checked the city and state on addresses in {checked}, so anyone saved without an address is missing."]
    return "\n".join([*lines, *problems])


# --- The turn -----------------------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Open:
    """Hearth asked which person. Kept in memory only, for the next message."""

    ask: Ask
    people: tuple[Who, ...]
    at: float


_OPEN: dict[tuple[str, str], _Open] = {}


def _key(ctx: TurnContext) -> tuple[str, str]:
    return str(ctx.chat_id), str(ctx.user_id or "")


def _choice(asked: _Open, text: str) -> Who | None:
    text = re.sub(r"^(?:i mean(?:t)?|the one|the)\s+", "", text.strip(" .!"), flags=re.IGNORECASE)
    if re.fullmatch(r"#?\d{1,2}", text):
        number = int(text.lstrip("#"))
        return asked.people[number - 1] if 1 <= number <= len(asked.people) else None
    wanted = {word for word in _words(text) if word not in _LINKING}
    hits = [one for one in asked.people if wanted and wanted <= set(_words(f"{one.name} {one.detail}")) | one.find]
    return hits[0] if len(hits) == 1 else None


def _answered(ctx: TurnContext) -> tuple[Ask, Who] | None:
    asked = _OPEN.get(_key(ctx))
    if asked is None or time.time() - asked.at > _KEEP_S:
        return None
    who = _choice(asked, ctx.user_text)
    return (asked.ask, who) if who else None


def should_run(ctx: TurnContext) -> bool:
    from hearth_nb.send_turn import in_media_caption_turn

    if (
        not enabled() or scheduled_run_active() or ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context
        or in_media_caption_turn()
    ):
        return False
    if _answered(ctx) is not None or parse(ctx.user_text) is not None:
        return True
    _OPEN.pop(_key(ctx), None)  # an answer counts only straight after the question
    return False


def _look_up(ask: Ask, who: Who | None, data_dir: Path) -> tuple[str | None, tuple[Who, ...]]:
    """The reply, or None when this isn't about a person; and the people to choose from when it asks which one."""
    tz = ZoneInfo(default_user_timezone())
    now = datetime.now(tz)
    if who is None:
        cards: tuple[ContactCard, ...] = ()
        problems = []
        if not nb_contacts_enabled():
            problems.append("Contacts is turned off, so I didn't check it.")
        else:
            listed = list_contacts()
            cards = listed.matches
            if listed.permission != "granted":
                problems.append(listed.detail or "I couldn't read Contacts just now.")
        try:
            store = _notebook_backend_readonly(data_dir)
            people = list_active_people(store) if store else []
        except sqlite3.Error:
            people = []
        if ask.kind == "place":
            return _place(ask, cards, people, problems), ()
        matches = resolve(ask.who, cards, people, complete=not problems)
        if len(matches) > 1:
            shown = tuple(matches[:_MAX_NAMES])
            lines = [f"I know {len(matches)} people that could be. Which one do you mean?"]
            lines += [f"{i}. {one.name}" + (f" ({one.detail})" if one.detail else "") for i, one in enumerate(shown, 1)]
            return "\n".join(lines), shown
        if not matches:
            if ask.unsure:
                return None, ()
            name = _clean(ask.who, 80)
            if len(_words(name)) < 2:
                return " ".join([f"I couldn't find {name} in Contacts or in what you've told me. Give me a full name or an email address and I'll look for that.", *problems]), ()
            matches = [Who(name, known=False)]
        who = matches[0] if not problems else replace(matches[0], why="I couldn't check Contacts")
    found = collect(who, data_dir=data_dir, tz=tz, now=now)
    if who.why:
        found.missed.insert(0, "Contacts")
    return render(ask, who, found, now), ()


async def handle_turn(ctx: TurnContext) -> str | None:
    from hearth_nb.memory.bootstrap import private_owner_turn

    ask, who = _answered(ctx) or (parse(ctx.user_text), None)
    _OPEN.pop(_key(ctx), None)
    if ask is None:
        return None
    if not private_owner_turn(ctx):
        return "I only look up people for this Mac's owner, in our private chat. I haven't checked anything."
    reply, choices = await to_thread_with_context(_look_up, ask, who, ctx.settings.data_dir)
    if choices:
        _OPEN[_key(ctx)] = _Open(ask, choices, time.time())
        while len(_OPEN) > _MAX_CHATS:
            _OPEN.pop(next(iter(_OPEN)))
    return reply
