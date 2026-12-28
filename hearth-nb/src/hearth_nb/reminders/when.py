"""HEA-661: read the time in a reminder request, all of it or not at all.

Every word of the time has to be understood. Otherwise the answer is a question for the user,
so a reminder is never set for part of what was said ("3 pm" as 3, "Friday at 9" as the next 9).
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone

ASK_WHEN = "What date and time should I set for this reminder?"
ASK_TIME = "What time should I set for this reminder?"
PASSED = "That time has already passed. What date and time should I set for this reminder?"
SKIPPED = "The clocks change then, so that time doesn't exist. What time should I set for this reminder?"

_WORDS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30, "forty-five": 45,
}
_HOURS = tuple(word for word, number in _WORDS.items() if 1 <= number <= 12 and word not in {"a", "an"})
_NEAR = {"today": 0, "tomorrow": 1, "day after tomorrow": 2}
_N = rf"(?:\d{{1,4}}|{'|'.join(_WORDS)})"
_WEEKDAY = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day"
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
_OFFSET = rf"in\s+(?:half\s+an\s+hour|{_N}\s+(?:minutes?|mins?|hours?|hrs?))"
_CLOCK = (
    r"(?:(?:at|by)\s+)?(?:noon|midnight|\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.?|p\.m\.?)(?![a-z])|\d{1,2}:\d{2})"
    r"|(?:(?:at|by)\s+)?(?:half\s+past|quarter\s+(?:past|to))\s+"
    rf"(?:\d{{1,2}}|{'|'.join(_HOURS)})(?:\s*(?:am|pm|a\.m\.?|p\.m\.?)(?![a-z]))?"
    r"|(?:at|by)\s+\d{1,2}(?:\s+o'?clock)?"
)
_PART = r"(?:in\s+the|this)\s+(?:morning|afternoon|evening)|tonight"
_DATE = (
    rf"(?:on\s+|by\s+)?(?:(?:the\s+)?day\s+after\s+tomorrow|today|tomorrow(?:\s+(?:morning|afternoon|evening|night))?"
    rf"|(?:(?:next|this)\s+)?{_WEEKDAY}(?:\s+(?:morning|afternoon|evening|night))?"
    rf"|\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?"
    rf"|{_MONTH}\s+{_DAY}(?:,?\s+\d{{4}})?|(?:the\s+)?{_DAY}\s+(?:of\s+)?{_MONTH}(?:,?\s+\d{{4}})?)"
    rf"|in\s+{_N}\s+(?:days?|weeks?)"
)
_PIECE = rf"(?:{_DATE}|{_CLOCK}|{_PART})(?![\w/-]|:\d)"
_WHEN = rf"(?:{_OFFSET}(?![\w/-]|:\d)|{_PIECE}(?:,?\s+{_PIECE}){{0,3}})"
_COURTESY = r"(?:,?\s+(?:please|thanks|thank\s+you))?"

_BEFORE_TASK = re.compile(
    rf"remind\s+me\s+(?P<when>{_WHEN}),?\s+(?:to|about)\s+(?P<task>.+?){_COURTESY}\s*[.!?]*\s*",
    re.IGNORECASE,
)
_AFTER_TASK = re.compile(
    rf"remind\s+me\s+(?:to|about)\s+(?P<task>.+?),?\s+(?P<when>{_WHEN}){_COURTESY}\s*[.!?]*\s*",
    re.IGNORECASE,
)
# HEA-664: the ways people ask for a reminder, each read as "remind me ...".
_HEARTH = r"\s*(?:(?:hey|hi|ok|okay)(?:\s+hearth)?[,!]?\s+|hearth[,:]?\s+)?"
_ASK = (
    r"(?:(?:please\s+)?(?:can|could|would|will)\s+you\s+(?:please\s+)?|i(?:\s+need|\s+want|'d\s+like)\s+you\s+to\s+"
    r"|(?:please\s+)?(?:make\s+sure|be\s+sure|don't\s+forget)\s+(?:to\s+|you\s+)|please\s+)?"
)
_VERB = re.compile(
    rf"{_HEARTH}(?:(?P<lead>{_WHEN}),?\s+)?(?:(?:{_ASK}(?:remind|ping|nudge)|would\s+you\s+mind\s+reminding)\s+me"
    r"|i(?:'ll|\s+will)?\s+need\s+reminding)\s+(?P<rest>.+)",
    re.IGNORECASE | re.DOTALL,
)
_NOUN = re.compile(
    rf"{_HEARTH}(?:{_ASK}(?:set|add|create|make|schedule)(?:\s+up)?\s+(?:me\s+)?"
    r"|i(?:\s+need|\s+want|'d\s+like)\s+|(?:can|could|may)\s+i\s+(?:get|have)\s+)"
    r"(?:a\s+|an\s+)?reminder(?:\s+for\s+me)?(?:\s+|(?=[:,]))(?P<rest>.+)",
    re.IGNORECASE | re.DOTALL,
)
_FORGET = re.compile(rf"{_HEARTH}(?:please\s+)?(?:don't|do\s+not)\s+let\s+me\s+forget\s+(?P<rest>.+)", re.IGNORECASE | re.DOTALL)
_EVERY = (
    rf"(?:every\s?day|daily|every\s+weekday|(?:on\s+)?weekdays|every\s+(?:morning|afternoon|evening|night)"
    rf"|every\s+{_WEEKDAY}s?(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+){_WEEKDAY}s?)*"
    rf"|(?:on\s+)?{_WEEKDAY}s(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+){_WEEKDAY}s)*)"
)
_SERIES = rf"(?:(?P<days>{_EVERY}),?\s+(?P<clock>{_CLOCK})|(?P<clock2>{_CLOCK}),?\s+(?P<days2>{_EVERY}))(?![\w/-]|:\d)"
_SERIES_BEFORE = re.compile(rf"remind\s+me\s+{_SERIES},?\s+(?:to|about)\s+(?P<task>.+?){_COURTESY}\s*[.!?]*\s*", re.IGNORECASE)
_SERIES_AFTER = re.compile(rf"remind\s+me\s+(?:to|about)\s+(?P<task>.+?),?\s+{_SERIES}{_COURTESY}\s*[.!?]*\s*", re.IGNORECASE)
_STARTS_WITH_TIME = re.compile(rf"(?:(?:{_WHEN})(?![\w/-]|:\d)|{_EVERY}\b)", re.IGNORECASE)
_NAMES_TIME = re.compile(rf".*(?<![\w/:.-])(?:{_WHEN}|{_EVERY})(?![\w/-]|:\d)", re.IGNORECASE | re.DOTALL)
_ANSWER = re.compile(
    rf"\s*(?:(?:how\s+about|let's\s+(?:say|do)|make\s+it|say|maybe)\s+)?(?:for\s+)?"
    rf"(?:(?P<when>{_WHEN})|(?P<hour>\d{{1,2}}(?:\s+o'?clock)?))(?:\s+(?:works|is\s+(?:fine|good)|sounds\s+good))?{_COURTESY}\s*[.!?]*\s*",
    re.IGNORECASE,
)
_ANYWHERE = re.compile(rf"(?<![\w/:.-]){_WHEN}(?=(?P<rest>\s+\w+)?)", re.IGNORECASE)
_ENDS_WITH_TIME = re.compile(rf".*?(?<![\w/:.-]){_WHEN}", re.IGNORECASE)
_REPEATS = re.compile(rf"\b(?:every|each|daily|weekly|monthly|yearly|annually|weekdays|weekends|{_WEEKDAY}s)\b", re.IGNORECASE)
# Words that make the named time something other than the reminder's own local time.
_SHIFTED = re.compile(
    r"\b(?:before|after|earlier|later|until|utc|gmt|[ecmp][sd]?t|eastern|central|mountain|pacific|\w+\s+time"
    r"|months?|monthly|years?|yearly|annually)\b",
    re.IGNORECASE,
)
_TIME_WORD = re.compile(
    rf"\b(?:today|tonight|tomorrow|noon|midnight|morning|afternoon|evening|weekend|{_WEEKDAY})\b", re.IGNORECASE
)
_OLD_TIME = re.compile(rf"\b(?:my|the)\s+{_WHEN}(?=\s+(?:reminder|one)\b)", re.IGNORECASE)
_PARTS = re.compile(r"\b(morning|afternoon|evening|night|tonight)\b", re.IGNORECASE)


# A second reminder, or a change to another one. Read as one task, it would vanish into the title.
# A question after the request ("... Also what's the weather?") stays there: the reminder is still
# saved for the right time, which qwen4 didn't manage in live runs.
_SECOND_REQUEST = re.compile(
    rf"\bremind\s+me\b|\band\b.*\breminders?\b|(?<![\w/:.-]){_WHEN},?\s+and\b", re.IGNORECASE | re.DOTALL
)


def as_remind_me(text: str) -> str | None:
    """An everyday request for a reminder, reworded to start with "remind me", or None."""
    text = (text or "").replace("’", "'").strip()
    if match := _VERB.fullmatch(text):
        rest = match["rest"]
        if match["lead"]:  # "Tomorrow at 10, remind me to call the bank"
            return f"remind me {match['lead']} {rest}" if re.match(r"(?:to|about)\b", rest, re.IGNORECASE) else None
        polite = re.match(r"(?:please\s+)?remind\b", text, re.IGNORECASE) is None
        if re.match(r"to\b", rest, re.IGNORECASE) or _STARTS_WITH_TIME.match(rest):
            return f"remind me {rest}"
        # "Could you remind me about the lease?" asks what Hearth knows, unless there is a time.
        if re.match(r"about\b", rest, re.IGNORECASE) and (not polite or _NAMES_TIME.match(rest)):
            return f"remind me {rest}"
        return None
    match = _NOUN.fullmatch(text)
    rest = (match or _FORGET.fullmatch(text) or {"rest": ""})["rest"].lstrip(" :,-")
    if not rest or re.search(r"\bapple\b|\breminders\s+app\b", text, re.IGNORECASE):
        return None
    if match is not None:
        rest = re.sub(r"^for\s+(?=\d{1,2}(?::\d{2})?\s+(?:to|about)\b)", "at ", rest, flags=re.IGNORECASE)
        timed = re.sub(r"^for\s+", "", rest, flags=re.IGNORECASE)
        if when := _STARTS_WITH_TIME.match(timed):
            task = timed[when.end():].lstrip(" ")
            task = re.sub(r"^[:,-]\s*(?!(?:to|about)\b)", "to ", task, flags=re.IGNORECASE)
            return f"remind me {when[0]} {task.lstrip(':,- ')}".rstrip()
        rest = re.sub(r"^for\b", "about", rest, flags=re.IGNORECASE)
        return f"remind me {rest}" if re.match(r"(?:to|about)\b", rest, re.IGNORECASE) else None
    return f"remind me {rest}" if re.match(r"(?:to|about)\b", rest, re.IGNORECASE) else f"remind me about {rest}"


def split_series(text: str, now: datetime) -> tuple[str, str, datetime] | None:
    """Task, repeat rule and clock time (today) of "remind me every weekday at 9 to ...", if that is all of it."""
    asked = as_remind_me(text) or ""
    match = _SERIES_BEFORE.fullmatch(asked) or _SERIES_AFTER.fullmatch(asked)
    if match is None:
        return None
    task = match["task"].strip(" .,")
    if not task or _REPEATS.search(task) or _ENDS_WITH_TIME.fullmatch(task) or _SECOND_REQUEST.search(task):
        return None
    days = (match["days"] or match["days2"]).lower()
    part = named[0] if (named := _PARTS.findall(days)) else ""
    clock = _clock(match["clock"] or match["clock2"], part, dated=True)
    if clock is None:
        return None
    if part or re.fullmatch(r"every\s?day|daily", days):
        rule = "daily"
    elif "weekday" in days:
        rule = "weekdays"
    else:
        rule = ", ".join(re.findall(_WEEKDAY, days))
    return task, rule, now.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)


def without_time(title: str) -> str:
    """A title from the model without the day or time that it put at the end ("Pay the bill (Friday at 9)")."""
    short = re.sub(rf"[\s,(–—-]+{_WHEN}\)?\s*$", "", title or "", flags=re.IGNORECASE).strip()
    return short or title


def read_answer(text: str) -> str | None:
    """The time phrase of a message that is nothing but a time, such as "tomorrow at 3 pm" or "9"."""
    match = _ANSWER.fullmatch((text or "").replace("’", "'"))
    return None if match is None else match["when"] or f"at {match['hour']}"


def split_request(text: str) -> tuple[str, str] | None:
    """The task and the time phrase of a one-time "remind me" request, if together they are all of it."""
    text = as_remind_me(text) or ""
    if _REPEATS.search(text):
        return None
    match = _BEFORE_TASK.fullmatch(text)
    if match is not None and _ENDS_WITH_TIME.fullmatch(match["task"].strip(" .,")):
        return None  # "at 9 to check the compass tomorrow" names two times
    match = match or _AFTER_TASK.fullmatch(text)
    if match is None:
        return None
    task = match["task"].strip(" .,")
    return (task, match["when"]) if task and not _SECOND_REQUEST.search(task) else None


def due_from_text(text: str, now: datetime) -> datetime | str:
    """The one time that a message names, in the zone of ``now``, or a question for the user."""
    text = (text or "").replace("’", "'")
    if (request := split_request(text)) is not None:
        return parse_when(request[1], now)
    if _SHIFTED.search(text):
        return ASK_WHEN
    text = _OLD_TIME.sub(" ", text)  # "move the 3 pm reminder to 5 pm" names an old time first
    found, unread = [], text
    for match in _ANYWHERE.finditer(text):
        phrase = match[0]
        if re.fullmatch(r"(?:at|by)\s+\d{1,2}", phrase, re.IGNORECASE) and match["rest"] and match["rest"].strip().lower() not in {
            "to", "about", "for", "and", "please", "instead",
        }:
            continue  # "look at 5 maps"
        unread = unread.replace(phrase, " ", 1)
        found.append(phrase)
    if len(found) != 1 or _TIME_WORD.search(unread):
        return ASK_WHEN
    return parse_when(found[0], now, repeats=_REPEATS.search(text) is not None)


def mentions_new_time(text: str) -> bool:
    """False for "rename my 3 pm reminder to checkup", where the reminder keeps its time."""
    rest = _OLD_TIME.sub(" ", (text or "").replace("’", "'"))
    return any(pattern.search(rest) for pattern in (_ANYWHERE, _TIME_WORD, _SHIFTED)) or re.search(r"\d", rest) is not None


def due_for_request(text: str, due_iso: str | None, now: datetime, *, repeats: bool = False) -> datetime | str:
    """The due time of a reminder tool call. The model has no clock, so the user's words come first.

    The model's time is used only if the words name no single clear time and it isn't in the past.
    A repeating reminder takes just the clock time and the day from it, so there an old date is fine.
    """
    said = due_from_text(text, now)
    if isinstance(said, datetime) or said in {PASSED, SKIPPED} and not repeats:
        return said
    try:
        due = datetime.fromisoformat((due_iso or "").replace("Z", "+00:00"))
    except ValueError:
        return said
    due = due.replace(tzinfo=now.tzinfo) if due.tzinfo is None else due.astimezone(now.tzinfo)
    return due if repeats or due.astimezone(timezone.utc) > now.astimezone(timezone.utc) else said


def parse_when(phrase: str, now: datetime, *, repeats: bool = False) -> datetime | str:
    """A future instant in the zone of ``now``, or a question for the user."""
    phrase = " ".join(phrase.replace("’", "'").split()).strip(" ,.")
    if re.fullmatch(_OFFSET, phrase, re.IGNORECASE):
        return _offset(phrase, now)
    if re.fullmatch(_WHEN, phrase, re.IGNORECASE) is None:
        return ASK_WHEN
    dates, clocks, parts, at = [], [], [], 0
    while at < len(phrase):
        rest = phrase[at:]
        for kind, pattern in ((dates, _DATE), (clocks, _CLOCK), (parts, _PART)):
            if match := re.match(rf"(?:{pattern})(?![\w/-]|:\d)", rest, re.IGNORECASE):
                kind.append(match[0])
                at += match.end()
                break
        else:
            return ASK_WHEN
        at += len(phrase[at:]) - len(phrase[at:].lstrip(" ,"))
    named = [one.lower() for one in _PARTS.findall(" ".join([*dates, *parts]))]
    if len(dates) > 1 or len(clocks) > 1 or len(named) > 1:
        return ASK_WHEN
    day: date | None = None
    rolls = 0  # days to add when the time has passed today
    if dates:
        resolved = _date(dates[0], now)
        if isinstance(resolved, str):
            return resolved
        day, rolls = resolved
    elif any("this" in one.lower() for one in parts) or named == ["tonight"]:
        day = now.date()
    if not clocks:
        if dates and re.match(r"in\s", dates[0], re.IGNORECASE) and not named:
            return _local(day, now.time().replace(second=0, microsecond=0, tzinfo=None), now)
        return ASK_TIME
    clock = _clock(clocks[0], named[0] if named else "", dated=day is not None or repeats)
    if clock is None:
        return ASK_TIME if dates else ASK_WHEN
    hour, minute, either = clock
    if day is None:
        # A bare "at 5" is the next time a clock shows 5. The reply states which one that is.
        for hours in range(0, 48, 12 if either else 24):
            wall = datetime.combine(now.date(), time(hour, minute)) + timedelta(hours=hours)
            due = _local(wall.date(), wall.time(), now)
            if due != PASSED:
                return due
        return ASK_WHEN
    due = _local(day, time(hour, minute), now)
    if due == PASSED and rolls:
        return _local(day + timedelta(days=rolls), time(hour, minute), now)
    return due


def _number(word: str) -> int:
    return int(word) if word.isdigit() else _WORDS[word.lower()]


def _offset(phrase: str, now: datetime) -> datetime | str:
    if "half" in phrase.lower():
        amount = timedelta(minutes=30)
    else:
        _, number, unit = phrase.split()
        count = _number(number)
        amount = timedelta(hours=count) if unit.lower().startswith("h") else timedelta(minutes=count)
    if not amount:
        return ASK_WHEN
    return (now.astimezone(timezone.utc) + amount).astimezone(now.tzinfo)


def _date(phrase: str, now: datetime) -> tuple[date, int] | str:
    from hearth_nb.everyday import EverydayResult, parse_date_phrase

    phrase = re.sub(r"^(?:on|by)\s+", "", phrase.lower())
    phrase = re.sub(r"\s+(?:morning|afternoon|evening|night)$", "", phrase)
    if phrase.startswith("in "):
        _, number, unit = phrase.split()
        return now.date() + timedelta(days=_number(number) * (7 if unit.startswith("week") else 1)), 0
    phrase = re.sub(r"^the\s+", "", phrase)
    if phrase in _NEAR:
        return now.date() + timedelta(days=_NEAR[phrase]), 0
    phrase = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", phrase).replace(" of ", " ")
    parsed = parse_date_phrase(phrase, now)
    if parsed is None:
        return ASK_WHEN
    if isinstance(parsed, EverydayResult):
        return "I couldn't tell which date you mean. What date and time should I set for this reminder?"
    day, year_assumed = parsed
    if re.fullmatch(_WEEKDAY, phrase):
        return day, 7
    if year_assumed and day < now.date():
        try:
            day = day.replace(year=day.year + 1)
        except ValueError:
            return ASK_WHEN
    return day, 0


def _clock(phrase: str, part: str, *, dated: bool) -> tuple[int, int, bool] | None:
    """Hour, minute, and whether the hour could be either half of the day."""
    phrase = re.sub(r"^(?:at|by)\s+", "", phrase.lower()).replace(".", "")
    if spoken := re.fullmatch(r"(half|quarter)\s+(past|to)\s+([\w]+?)\s*(am|pm)?", phrase):
        hour = int(spoken[3]) if spoken[3].isdigit() else _WORDS[spoken[3]]
        if not 1 <= hour <= 12:
            return None
        if spoken[2] == "to":
            if spoken[4] and hour == 12:
                return None  # "quarter to 12 pm" is in the morning
            hour = hour - 1 or 12
        minute = 30 if spoken[1] == "half" else 15 if spoken[2] == "past" else 45
        phrase = f"{hour}:{minute} {spoken[4] or ''}".strip()
    if phrase == "noon":
        return (12, 0, False) if part in {"", "afternoon"} else None
    if phrase == "midnight":
        # "Friday at midnight" can mean either end of Friday.
        return (0, 0, False) if not part and not dated else None
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm|o'?clock)?", phrase)
    if match is None:
        return None
    hour, minute, half = int(match[1]), int(match[2] or 0), match[3]
    if minute > 59 or hour > 23:
        return None
    if half in {"am", "pm"}:
        if not 1 <= hour <= 12 or part and (half == "am") != (part == "morning"):
            return None
        return hour % 12 + (12 if half == "pm" else 0), minute, False
    if hour == 0 or hour > 12 or len(match[1]) == 2 and match[1][0] == "0":
        # Written on a 24-hour clock. It has to agree with a named part of the day.
        return (hour, minute, False) if not part or (part == "morning") == (hour < 12) else None
    if part:
        if hour == 12 and part != "afternoon":
            return None  # "12 tonight" and "12 in the morning" can mean two different days
        return hour % 12 + (0 if part == "morning" else 12), minute, False
    if not dated:
        return hour % 12, minute, True
    # "Tomorrow at 9" is the morning and "tomorrow at 3" the afternoon. The reply states which.
    return (hour if hour >= 7 else hour + 12), minute, False


def _local(day: date, clock: time, now: datetime) -> datetime | str:
    due = datetime.combine(day, clock, tzinfo=now.tzinfo)
    if due.astimezone(timezone.utc).astimezone(now.tzinfo).replace(tzinfo=None) != due.replace(tzinfo=None):
        return SKIPPED
    return due if due.astimezone(timezone.utc) > now.astimezone(timezone.utc) else PASSED


def plain_time(when: datetime) -> str:
    """For example "Tue, Dec 29, 2026 at 3:00 PM AST"."""
    return f"{when:%a, %b} {when.day}, {when.year} at {when.hour % 12 or 12}:{when:%M %p %Z}".strip()
