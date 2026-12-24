"""Send clear calendar creates and moves through the gated calendar tools."""

from __future__ import annotations

import re
from bisect import bisect_left
from datetime import UTC, datetime, time

from nanobot.agent.tools.base import Tool

from hearth_nb.calendar_read import (
    _RE_NAMED_MONTH_DAY,
    _RE_NEXT_WEEK,
    _RE_SLASH_DATE,
    _RE_THE_ORDINAL,
    _MONTHS,
    _WD,
    _prepare_calendar_text,
)
from hearth_nb.calendar_write_routing import (
    _MOVE,
    user_message_requests_calendar_create,
    user_message_requests_calendar_move,
)
from hearth_nb.trip_planning import trip_calendar_args, trip_option_number
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult

_BLOCKED = re.compile(
    r"\b(?:and\s+then|and\s+also|then\s+also|also|remind(?:er)?|e-?mail|mail|text|message|"
    r"invite|every|daily|weekly|monthly|each)\b",
    re.IGNORECASE,
)

# "to my Hearth Test calendar" names the calendar; it must reach create_event so
# the write lands there (unknown names make the tool ask), never the default.
_NAMED_CALENDAR = re.compile(
    r"\s*\b(?:to|on|in|into)\s+(?:my|the)\s+(?P<name>[\w'&.\- ]{1,40}?)\s+calendar\b",
    re.IGNORECASE,
)
_CALLED = re.compile(
    r"^(?:an?\s+|the\s+)?(?:new\s+)?(?:event|appointment|meeting|entry)?\s*(?:called|named|titled)\s+",
    re.IGNORECASE,
)
_MOVE_DAY = "|".join((
    r"today|tomorrow|(?:next\s+|this\s+)?(?:" + "|".join(_WD) + r")",
    _RE_NEXT_WEEK.pattern,
    _RE_NAMED_MONTH_DAY.pattern,
    _RE_SLASH_DATE.pattern,
    _RE_THE_ORDINAL.pattern,
))
_MOVE_CLOCK = (
    r"(?P<meridiem_clock>(?:0?[1-9]|1[0-2])(?::[0-5][0-9])?\s*[ap]\.?m\.?)"
    r"|(?:[01]?[0-9]|2[0-3]):[0-5][0-9]|noon|midnight"
)
_MOVE_SOURCE = re.compile(
    rf"\s+(?:from|on)\s+(?P<day>{_MOVE_DAY})(?:\s+at\s+(?P<clock>{_MOVE_CLOCK}))?$",
    re.IGNORECASE,
)
_MOVE_REFERENCE_QUALIFIER = re.compile(
    rf"\b(?:from|on|at|before|after|around|between|during|tonight|yesterday|"
    rf"morning|afternoon|evening|(?:last|this|next)\s+(?:week|weekend|month)|{_MOVE_DAY}|{_MOVE_CLOCK})\b",
    re.IGNORECASE,
)
_MOVE_REFERENCE_QUESTION = "Which event should I move? Tell me its exact title, in quotes."
_MOVE_DESTINATION_SEPARATOR = re.compile(r"\s+to\b", re.IGNORECASE)
_QUOTE_PAIRS = {'"': '"', "“": "”", "‘": "’", "'": "'"}
_QUOTE_CHARS = set(_QUOTE_PAIRS) | set(_QUOTE_PAIRS.values())
_TITLE_PREFIXES = {"my", "the", "our"}
_TITLE_SUFFIXES = {"event", "appointment", "meeting"}
_GENERIC_WORDS = _TITLE_SUFFIXES | {"calendar", "sync", "call", "1:1"}
_GENERIC_WORDS |= {word + "s" for word in _GENERIC_WORDS}
_PRONOUN_PREFIXES = {
    "", "it", "that", "this", "them", "those", "that one", "this one", "the one",
    "the same one", "the last one", "the previous one", "the other one", "the next one", "the",
}
# A determiner plus generic nouns ("a meeting", "the other event", "these
# calls") names no event, so it gets the fixed question.
_GENERIC_DETERMINERS = {"a", "an", "the", "your", "some", "any", "these", "those", "this", "that"}
_GENERIC_MODIFIERS = {
    "one", "other", "next", "last", "previous", "earlier", "later", "same", "first", "upcoming", "new",
}
# Words a qualifier cut can leave behind ("the meeting this | afternoon").
_QUALIFIER_LEFTOVERS = {"this", "next", "last", "later", "earlier", "early", "late", "same"}
# The shared date and clock helpers search within a phrase. Require a complete
# destination first so unsupported time qualifiers fall through.
_MOVE_WHEN = re.compile(
    rf"(?:(?:on\s+)?(?P<day>{_MOVE_DAY})(?:\s+|$))?"
    rf"(?:(?:at\s+)?(?P<clock>{_MOVE_CLOCK}))?",
    re.IGNORECASE,
)


def parse_calendar_create_request(text: str, *, tz_name: str) -> dict | str | None:
    """Return create_event arguments, a clock clarification, or ``None`` to fall through."""
    from hearth_nb.calendar_write import (
        CalendarWriteAmbiguousTime,
        CalendarWriteClarify,
        CalendarWriteValidationError,
        parse_schedule_phrase,
    )

    if not text or _BLOCKED.search(text):
        return None
    if not user_message_requests_calendar_create(text) or user_message_requests_calendar_move(text):
        return None
    calendar: str | None = None
    if (named := _NAMED_CALENDAR.search(text)) is not None:
        calendar = named.group("name").strip()
        text = (text[: named.start()] + text[named.end() :]).strip()
    try:
        parsed = parse_schedule_phrase(text, tz_name=tz_name)
    except CalendarWriteAmbiguousTime as exc:
        for clause in re.split(r"\s+and\s+", text, flags=re.I)[1:]:
            if user_message_requests_calendar_create(clause) or user_message_requests_calendar_move(clause):
                return None
        return exc.question
    except (CalendarWriteClarify, CalendarWriteValidationError):
        return None
    title = _CALLED.sub("", parsed.title).strip() or parsed.title
    if title == "Event":
        return None
    args: dict = {
        "title": title,
        "start": parsed.start.isoformat(),
        "end": parsed.end.isoformat(),
    }
    if calendar:
        args["calendar"] = calendar
    if parsed.location:
        args["location"] = parsed.location
    return args


def _parse_move_clock(clock: str | None) -> time | None:
    from hearth_nb.calendar_write import _parse_clock

    if clock is None:
        return None
    parsed_clock = _parse_clock(clock)
    return time(*parsed_clock) if parsed_clock else time.fromisoformat(clock.zfill(5))


def _parse_move_request(text: str) -> tuple[str, str | None, time | None, str | None, time | None] | None:
    if _BLOCKED.search(text) or not user_message_requests_calendar_move(text):
        return None
    prepared = _prepare_calendar_text(text).lower()
    clauses = re.split(r"\s+(?:and|or|then)\s+|[;,\n]|[.?!]\s+", prepared)
    if any(
        user_message_requests_calendar_create(clause) or user_message_requests_calendar_move(clause)
        for clause in clauses[1:]
    ):
        return None

    # Reuse the routing verb pattern, including curly apostrophes in its lead-in.
    # That substitution preserves the offset into the original text.
    verb = _MOVE.match(text.replace("’", "'"))
    if verb is None:
        return None
    parts = re.fullmatch(r"(.*)\s+to\s+(.+)", text[verb.end():], re.I | re.S)
    if parts is None:
        return None
    reference, when = (part.strip() for part in parts.groups())
    if (
        len(clauses) > 1 and " to " in " ".join(reference.lower().split())
        and user_message_requests_calendar_move(clauses[0])
    ):
        return None
    source = _MOVE_SOURCE.search(reference)
    if source is not None:
        reference = reference[:source.start()]
    when = " ".join(_prepare_calendar_text(when).lower().split())
    timing = _MOVE_WHEN.fullmatch(when.rstrip(" .?!"))
    if timing is None or not (timing["day"] or timing["meridiem_clock"]):
        if _move_title_forms(reference)[0]:
            return None
        timing = None
    # Quoted references are matched exactly (or get the fixed question), so a
    # day word inside a quoted title must not send the turn to the model.
    elif not _quote_positions(reference) and _MOVE_REFERENCE_QUALIFIER.search(
        " ".join(_prepare_calendar_text(reference).lower().split())
    ):
        return None
    return (
        reference,
        " ".join(_prepare_calendar_text(source["day"]).lower().split()) if source else None,
        _parse_move_clock(source["clock"]) if source else None,
        timing["day"] if timing else None,
        _parse_move_clock(timing["clock"]) if timing else None,
    )


def _title_key(text: str) -> str:
    # Event creation stores a curly apostrophe as a straight one.
    return " ".join(text.replace("’", "'").casefold().split())


def _quote_positions(reference: str) -> list[int]:
    # An apostrophe inside a word (Don't, Don’t) is not a quote mark.
    return [
        index for index, char in enumerate(reference)
        if char in _QUOTE_CHARS and not (
            char in {"'", "’"} and 0 < index < len(reference) - 1
            and reference[index - 1].isalpha() and reference[index + 1].isalpha()
        )
    ]


def _move_title_forms(reference: str) -> tuple[set[str], bool]:
    """Return exact title forms and whether the reference was quoted."""
    quotes = _quote_positions(reference)
    if quotes:
        if len(quotes) != 2:
            return set(), True
        opening, closing = quotes
        if _QUOTE_PAIRS.get(reference[opening]) != reference[closing]:
            return set(), True
        prefix = _title_key(reference[:opening]).split()
        if prefix and prefix[0] in _TITLE_PREFIXES:
            prefix = prefix[1:]
        suffix = _title_key(reference[closing + 1:])
        if prefix and not (
            len(prefix) == 2 and prefix[0] in _TITLE_SUFFIXES and prefix[1] in {"called", "named", "titled"}
        ):
            return set(), True
        if suffix and suffix not in _TITLE_SUFFIXES:
            return set(), True
        title = _title_key(reference[opening + 1:closing])
        return ({title} if title else set()), True

    words = _title_key(reference).split()
    if not words:
        return set(), False
    pronoun = _title_key(reference.strip().rstrip(".?!")).split()
    if pronoun and pronoun[0] in {"my", "our"}:
        pronoun = pronoun[1:]
    stripped_generic_noun = bool(pronoun) and pronoun[-1] in _GENERIC_WORDS
    while pronoun and pronoun[-1] in _GENERIC_WORDS:
        pronoun.pop()
    if not pronoun or " ".join(pronoun) in _PRONOUN_PREFIXES:
        return set(), False
    if pronoun[0] in _GENERIC_DETERMINERS and all(word in _GENERIC_MODIFIERS for word in pronoun[1:]):
        return set(), False
    if stripped_generic_noun and all(word in _GENERIC_DETERMINERS | _GENERIC_MODIFIERS for word in pronoun):
        return set(), False

    forms = [words]
    if words[0] in _TITLE_PREFIXES:
        forms.append(words[1:])
    titles = {" ".join(form) for form in forms}
    if words[-1] in _TITLE_SUFFIXES:
        titles.update(" ".join(form[:-1]) for form in forms)
    return titles, False


def _move_names_no_event(text: str) -> bool:
    """Classify the reference when the deterministic move parser falls through."""
    verb = _MOVE.match(text.replace("’", "'"))
    if verb is None:
        return False
    rest = text[verb.end():]
    separator = _MOVE_DESTINATION_SEPARATOR.search(rest)
    quotes = _quote_positions(rest)
    if quotes and (separator is None or quotes[0] < separator.start()):
        # A title can contain " to ", and only one matching quote pair is valid.
        if len(quotes) < 2 or _QUOTE_PAIRS.get(rest[quotes[0]]) != rest[quotes[1]]:
            return True
        separator = _MOVE_DESTINATION_SEPARATOR.search(rest, quotes[1] + 1)
    reference = rest[:separator.start()] if separator else rest
    if not _quote_positions(reference):
        if qualifier := _MOVE_REFERENCE_QUALIFIER.search(reference):
            reference = reference[:qualifier.start()]
            kept = reference.split()
            while kept and _title_key(kept[-1]) in _QUALIFIER_LEFTOVERS:
                kept.pop()
            reference = " ".join(kept)
        words = _title_key(reference).split()
        if words and words[0] in {"my", "our"}:
            words = words[1:]
        if words and words[0] in {"it", "that", "this", "them", "those"}:
            return True
    if not _move_title_forms(reference)[0]:
        return True
    # Structural rule: a fallen-through move reaches the model only when its
    # reference is the exact title of an event Hearth can move. Anything else
    # (generic, descriptive, or unknown wording) names no event we can act on.
    from hearth_nb.calendar_event_registry import list_stored_calendar_events

    stored = {_title_key(event.title) for event in list_stored_calendar_events()}
    return not any(_move_title_forms(candidate)[0] & stored for candidate in _move_reference_candidates(rest, reference))


def _move_reference_candidates(rest: str, reference: str) -> list[str]:
    """The cut reference, plus each prefix before a " to " (titles can contain "to").

    A cut counts only when the text after its " to " is the destination, so a
    shorter stored title ("Trip") does not match a longer reference ("Trip to
    Mars to noon", "Trip to-do review to noon").
    """
    if _quote_positions(reference):
        return [reference]
    candidates: list[str] = []
    move_scan = None if _quote_positions(reference) else _MoveScan(rest)
    for index, match in enumerate(_MOVE_DESTINATION_SEPARATOR.finditer(rest)):
        if not _move_text_after_cut_is_destination(rest[match.end():], move_scan, match.end()):
            continue
        prefix = rest[:match.start()]
        if index == 0:
            candidates.append(reference)
        candidates.append(prefix)
        if source := _MOVE_SOURCE.search(prefix):
            candidates.append(prefix[:source.start()])
    if not candidates and _MOVE_DESTINATION_SEPARATOR.search(rest) is None:
        candidates.append(reference)
    return candidates


_MOVE_NEW_CLAUSE_VERB = (
    r"(?:please\s+)?(?:also\s+)?(?:book|add|schedule|create|put|set\s+up|pencil\s+in|"
    r"move|reschedule|push|shift|bump|change|cancel|delete|remove)"
)
# A new clause starts after a sentence end or semicolon, or at a conjunction
# (", then", " and", " then"), and only when a calendar verb follows.
_MOVE_CLAUSE_BOUNDARY = re.compile(
    rf"(?:;\s*|[.?!]\s+|\s*[,\n]\s*(?:(?:and|or|then)\s+)?|\s+(?:and|or|then)\s+)"
    rf"(?:(?:and\s+)?then\s+)?(?={_MOVE_NEW_CLAUSE_VERB}\b)",
    re.IGNORECASE,
)
# Time words an unsupported destination or alternative can use ("tomorrow
# afternoon", "4", "or later"). "to" is left out because it can start a title.
_MOVE_TIME_WORD = re.compile(
    r"(?:today|tonight|tomorrow|morning|afternoon|evening|night|noon|midnight|midday|sometime|soon|"
    r"asap|lunchtime|later|early|late|this|next|last|coming|the|in|of|at|on|by|before|after|around|or|"
    r"please|thanks|thank|you|"
    r"eastern|pacific|central|mountain|atlantic|alaska|hawaiian|utc|gmt|zulu|"
    r"et|est|edt|pt|pst|pdt|ct|cst|cdt|mt|mst|mdt|akt|akst|akdt|ht|hst|bst|cet|cest|"
    r"standard|daylight|time|timezone|"
    r"day|week|weekend|month|hours?|[0-9]{1,2}/[0-9]{1,2}(?:/[0-9]{2,4})?|[ap]\.?m\.?|[0-9]{1,2}(?:[:.][0-5][0-9]|st|nd|rd|th)?(?:[ap](?:\.)?m(?:\.)?)?|"
    + "|".join(_WD) + r"|" + "|".join(_MONTHS) + r")",
    re.IGNORECASE,
)
# Words that are time words only as part of a phrase.
_MOVE_TIME_PHRASES = {("end", "of"), ("first", "thing")}
_MOVE_TRAILING_PUNCTUATION = " .?!,;:-–—"
# An alternative time for the same move: "or to midnight", ", or Friday".
_MOVE_ALTERNATIVE = re.compile(
    rf"(?:\s*,\s*|\s+)or\s+(?=(?:to\s+)?(?:{_MOVE_DAY}|{_MOVE_CLOCK})\b|to\s+(?:0?[0-9]|1[0-9]|2[0-3])\b)",
    re.IGNORECASE,
)
# "Jan." / "Sept." before a day number is an abbreviation, not a sentence end.
_MOVE_ABBREV_DOT = re.compile(
    r"\b(?:jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.(?=\s+\d)", re.IGNORECASE
)
# "Mon." / "Fri." is an abbreviated weekday; the day pattern has no dot.
_MOVE_WEEKDAY_DOT = re.compile(
    r"\b(mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)\.(?=\s|$)", re.IGNORECASE
)


def _move_clause_is_when(clause: str) -> bool:
    """The clause is a complete day or time, apart from trailing punctuation."""
    clause = _MOVE_WEEKDAY_DOT.sub(r"\1", clause)
    when = " ".join(_prepare_calendar_text(clause).lower().split()).rstrip(_MOVE_TRAILING_PUNCTUATION)
    timing = _MOVE_WHEN.fullmatch(when)
    return bool(when) and timing is not None and bool(timing["day"] or timing["clock"])


def _move_clause_is_time_phrase(clause: str) -> bool:
    """A complete day or time, or an unsupported destination made only of time words.

    Unsupported destinations ("tomorrow afternoon", "tonight", "4") still fall
    through to the model, while other trailing words ("noon, the sequel") do not
    count as the destination.
    """
    if _move_clause_is_when(clause):
        return True
    text = " ".join(_prepare_calendar_text(clause).lower().split()).strip(_MOVE_TRAILING_PUNCTUATION)
    words = [
        part for word in text.split()
        for part in word.strip(_MOVE_TRAILING_PUNCTUATION).replace(",", " ").split()
    ]
    if not words:
        return False
    for index, word in enumerate(words):
        if _MOVE_TIME_WORD.fullmatch(word):
            continue
        pair_after = (word, words[index + 1]) if index + 1 < len(words) else None
        pair_before = (words[index - 1], word) if index > 0 else None
        if pair_after not in _MOVE_TIME_PHRASES and pair_before not in _MOVE_TIME_PHRASES:
            return False
    return True


class _MoveScan:
    """Clause boundaries, " to " separators, and valid "or" alternatives of one move text.

    Each list is computed once, and alternatives are validated right-to-left in
    one pass, so checking every " to " cut in a long message stays near linear.
    Positions refer to the scan text, with month abbreviation dots removed.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        scan = self.scan = _MOVE_ABBREV_DOT.sub(lambda m: m.group(0)[:-1], text)
        clause_starts = self.clause_starts = [m.start() for m in _MOVE_CLAUSE_BOUNDARY.finditer(scan)]
        separator_starts = self.separator_starts = [
            m.start() for m in _MOVE_DESTINATION_SEPARATOR.finditer(scan)
        ]
        self.text_separator_starts = [m.start() for m in _MOVE_DESTINATION_SEPARATOR.finditer(text)]
        valid: list[int] = []
        next_valid: int | None = None
        for alt in reversed(list(_MOVE_ALTERNATIVE.finditer(scan))):
            ends = []
            if (clause := _first_at_or_after(clause_starts, alt.end())) is not None:
                ends.append(clause)
            if next_valid is not None:
                ends.append(next_valid)
            end = min(ends) if ends else len(scan)
            # Whitespace after "or" is already consumed, so a leading "to" is not a separator.
            index = bisect_left(separator_starts, alt.end())
            if index < len(separator_starts) and separator_starts[index] < end:
                continue
            segment = re.sub(r"^\s*to\b", "", scan[alt.end():end], flags=re.IGNORECASE)
            if _move_clause_is_time_phrase(segment):
                valid.append(alt.start())
                next_valid = alt.start()
        self.valid_alternatives = valid[::-1]
        # Start offset of each suffix in the scan text; removing abbreviation dots shifts offsets.
        self.scan_offsets = [0] * (len(text) + 1)
        removed = 0
        dots = {m.end() - 1 for m in _MOVE_ABBREV_DOT.finditer(text)}
        for index in range(len(text) + 1):
            self.scan_offsets[index] = index - removed
            if index in dots:
                removed += 1


def _first_at_or_after(starts: list[int], position: int) -> int | None:
    index = bisect_left(starts, position)
    return starts[index] if index < len(starts) else None


def _move_text_after_cut_is_destination(
    after: str, move_scan: _MoveScan | None = None, offset: int = 0
) -> bool:
    """The text after a cut is the destination when no further " to " comes
    before the first real clause boundary, and, when a boundary or a further
    " to " exists, the text before that boundary is a complete day or time.

    A bare comma, dash, or "and"/"then"/"or" does not end the clause, because it
    can continue a title ("... to Noon, the Sequel to 5pm"). An "or" ends it only
    when the alternative after it is itself a time. With no boundary and no
    further " to ", the whole text must be a time phrase.

    move_scan is the analysis of the whole move text, with offset the start of
    after in it; without it, after is analyzed on its own.
    """
    if move_scan is None or move_scan.text[offset:] != after:
        move_scan, offset = _MoveScan(after), 0
    scan = move_scan.scan
    start = move_scan.scan_offsets[offset]
    ends = [
        position - start for starts in (move_scan.clause_starts, move_scan.valid_alternatives)
        if (position := _first_at_or_after(starts, start)) is not None
    ]
    if not ends and _first_at_or_after(move_scan.text_separator_starts, offset) is None:
        return _move_clause_is_time_phrase(scan[start:])
    clause_end = start + min(ends) if ends else len(scan)
    separator = _first_at_or_after(move_scan.separator_starts, start)
    if separator is not None and separator < clause_end:
        return False
    return _move_clause_is_when(scan[start:clause_end])


def _resolve_move_request(
    request: tuple[str, str | None, time | None, str | None, time | None], *, tz_name: str
) -> dict | str | None:
    from hearth_nb.calendar_event_registry import list_stored_calendar_events
    from hearth_nb.calendar_write import _MSG_UNKNOWN_EVENT_ID, _default_tz, _format_when_range, _resolve_day_phrase

    reference, source_phrase, source_clock, day_phrase, clock = request
    titles, quoted = _move_title_forms(reference)
    if not titles:
        return _MOVE_REFERENCE_QUESTION
    candidates = [event for event in list_stored_calendar_events() if _title_key(event.title) in titles]
    if not candidates:
        return _MSG_UNKNOWN_EVENT_ID
    tz = _default_tz(tz_name)
    now = datetime.now(tz)
    # Source timing can distinguish unquoted duplicates of the same title.
    ambiguous_title = len(candidates) > 1 and (quoted or len({_title_key(event.title) for event in candidates}) > 1)
    if source_phrase and not ambiguous_title:
        source_day = _resolve_day_phrase(source_phrase, now.date())
        if source_day is None:
            return None
        candidates = [
            event for event in candidates
            if (local_start := event.start.astimezone(tz)).date() == source_day
            and (source_clock is None or time(local_start.hour, local_start.minute) == source_clock)
        ]
    if not candidates:
        return _MSG_UNKNOWN_EVENT_ID
    if len(candidates) > 1:
        options = [f"{event.title!r} ({_format_when_range(event.start, event.end)})" for event in candidates]
        return f"Which event should I move? {', '.join(options[:-1])} or {options[-1]}"
    event = candidates[0]
    start = event.start.astimezone(tz)
    day = _resolve_day_phrase(day_phrase, now.date()) if day_phrase else start.date()
    if day is None:
        return None
    destination = datetime.combine(day, clock or start.time(), tzinfo=tz)
    if destination.timestamp() < now.timestamp() and day_phrase:
        slash_date = _RE_SLASH_DATE.fullmatch(day_phrase)
        if _RE_NAMED_MONTH_DAY.fullmatch(day_phrase) or (slash_date and slash_date[3] is None):
            try:
                destination = destination.replace(year=destination.year + 1)
            except ValueError:
                return None
    if (
        destination.astimezone(UTC).astimezone(tz) != destination
        or destination.replace(fold=0).utcoffset() != destination.replace(fold=1).utcoffset()
        or destination.timestamp() < now.timestamp()
    ):
        return None
    return {"event_id": event.event_id, "start": destination.isoformat()}


def _approval_user_reply(content: str) -> str:
    marker = "Tell the user: "
    if marker in content:
        return content.split(marker, 1)[-1].strip()
    return content.strip()


async def request_calendar_write(ctx: TurnContext, tool: Tool, request: dict) -> HandlerResult:
    from hearth_nb.action_verify import classify_tool_result

    content = str(await tool.execute(**request))
    ctx.state.tool_results.append(
        classify_tool_result(tool.name, content, source="deterministic_calendar")
    )
    if ctx.tracing_hook is not None:
        ctx.tracing_hook.record_deterministic_tool(tool.name, result=content)
    reply = _approval_user_reply(content) if "APPROVAL_REQUIRED" in content else content
    return HandlerResult(reply=reply, run_finalize_reply=True, tools_invoked=[tool.name])


class CalendarWriteEarlyHandler:
    name = "calendar_write_early"

    def match(self, ctx: TurnContext) -> bool:
        from hearth_nb.calendar_write import nb_calendar_write_enabled
        from hearth_nb.intent_router import TurnIntent
        from hearth_nb.reminders.runtime import default_user_timezone

        if not nb_calendar_write_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        if getattr(ctx.turn_route, "turn_intent", None) != TurnIntent.CALENDAR_WRITE:
            return False
        if ctx.registry is None:
            return False
        if ctx.registry.get("update_event") is not None and (
            _parse_move_request(ctx.user_text) is not None
            or (user_message_requests_calendar_move(ctx.user_text) and _move_names_no_event(ctx.user_text))
        ):
            return True
        return (
            ctx.registry.get("create_event") is not None
            and (trip_option_number(ctx.user_text) is not None
                 or parse_calendar_create_request(ctx.user_text, tz_name=default_user_timezone()) is not None)
        )

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        from hearth_nb.reminders.runtime import default_user_timezone

        if ctx.registry is None:
            return None
        tz_name = default_user_timezone()
        if (move := _parse_move_request(ctx.user_text)) is not None:
            tool_name = "update_event"
            request = _resolve_move_request(move, tz_name=tz_name)
        elif (
            ctx.registry.get("update_event") is not None
            and user_message_requests_calendar_move(ctx.user_text)
            and _move_names_no_event(ctx.user_text)
        ):
            return HandlerResult(reply=_MOVE_REFERENCE_QUESTION)
        elif (number := trip_option_number(ctx.user_text)) is not None:
            tool_name = "create_event"
            request = trip_calendar_args(ctx.settings.data_dir, ctx.chat_id, number)
        else:
            tool_name = "create_event"
            request = parse_calendar_create_request(ctx.user_text, tz_name=tz_name)
        tool = ctx.registry.get(tool_name)
        if request is None or tool is None:
            return None
        if isinstance(request, str):
            return HandlerResult(reply=request)
        return await request_calendar_write(ctx, tool, request)
