"""Does a phrase like "was removed" claim that Hearth did it? (HEA-589)

``action_verify`` replaces a reply that claims an action no tool result backs. Words such
as "deleted" are also how ordinary answers describe the world ("Firefly was cancelled in
2002"), so a match counts as a claim unless the turn shows it is a description.

Unsure means claim: only a question or a writing request can turn a match into a
description, and "I removed it" or "Removed your reminder" always stays a claim.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
_CLAUSE_BREAK = re.compile(r"[.!?;:,\n—–]|\s-\s|\b(?:but|so|then)\b", re.IGNORECASE)
_CLAUSE_LIMIT = 240
_LEAD = (
    r"^\W*(?:(?:hi|hey|hello|hearth|ok|okay|so|and|also|please|thanks|quick question)\b\W*)*"
)
_AUX = (
    r"(?:is|are|was|were|do|does|did|has|have|had|can|could|should|would|will|might|"
    r"happens?|happened|makes?|causes?|to)\b"
)
# "How does …", "Why was …", "What happens when …": asks how something works.
_EXPLAIN = re.compile(
    _LEAD + r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?)?"
    r"(?:how\s+come\b|(?:how|why)\s+" + _AUX + r"|what\s+(?:happens?|does|do)\b|"
    r"when\s+(?:is|are|do|does)\b|explain\b|describe\b|tell\s+me\s+(?:how|why)\b)",
    re.IGNORECASE,
)
_YES_NO = re.compile(
    _LEAD + r"(?:is|are|was|were|do|does|did|has|have|had|should|isn['’]t|wasn['’]t|didn['’]t)\b",
    re.IGNORECASE,
)
_ASK = re.compile(
    _LEAD + r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?)?"
    r"(?:(?:what|who|when|where|which|how|why)(?:['’]s\b|\s+(?:\w+\s+){0,3}?" + _AUX + r")|"
    r"who\s+\w+ed\b|any\s+[^.!]*\?|tell\s+me\b|give\s+me\b|recipe\b|define\b|summari[sz]e\b|compare\b)",
    re.IGNORECASE,
)
_COMPOSE = re.compile(
    _LEAD + r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?)?(?:help\s+me\s+)?"
    r"(?:translate|rephrase|rewrite|reword|proofread|"
    r"(?:write|draft|compose)\s+(?:me\s+)?(?:an?|the)\s+(?:\w+\s+){0,3}?"
    r"(?:email|e-mail|message|text|letter|poem|story|post|reply|paragraph|essay|summary))\b",
    re.IGNORECASE,
)
_REMOVE_VERB = re.compile(
    r"\b(?:cancel|delete|remove|erase|clear|wipe|drop|undo|get\s+rid\s+of|take\s+\w+\s+off)\b|"
    r"\b(?:have|get|want|need|like)\s+(?:\S+\s+){1,4}?(?:cancell?ed|removed|deleted)\b",
    re.IGNORECASE,
)
_HOW_TO = re.compile(_LEAD + r"how\s+(?:do|can|could|should|would|to)\b", re.IGNORECASE)
_JOINED_REQUEST = re.compile(
    r"(?:\band|\bthen|,)\s+(?:then\s+|please\s+|also\s+)*"
    r"(?:cancel|delete|remove|erase|clear|wipe|drop|undo|get\s+rid\s+of)\s+"
    r"(?:it|that|this|them|those|these|the|my|our|all)\b",
    re.IGNORECASE,
)
# "Is there any way you could delete …", "When can you cancel …"; not "How can you remove …".
_CAN_YOU_REMOVE = re.compile(
    r"\b(?:(?:can|could|will|would)\s+you|you\s+(?:can|could|will|would))\s+(?:please\s+)?"
    r"(?:cancel|delete|remove|erase|clear|wipe|drop|undo|get\s+rid\s+of)\b",
    re.IGNORECASE,
)
# "My trip got cancelled": the person says it happened. Not "I want it cancelled".
_TOLD_US = re.compile(
    r"\b(?:got|was|were|is|has\s+been|have\s+been)\s+(?:\w+ly\s+|just\s+)?"
    r"(?:cancell?ed|removed|deleted)\b",
    re.IGNORECASE,
)
_WISH = re.compile(
    r"\?|\b(?:want|wanted|need|needs|like|wish|hope|should|supposed|sure|please|check|confirm|"
    r"verify|you|hearth)\b",
    re.IGNORECASE,
)
# "How about deleting it?", "Why don't you remove it?", "Did you cancel it?"
_ASKS_HEARTH = re.compile(
    r"\b(?:(?:how|what)\s+about|why\s+(?:don['’]?t\s+you|not)|(?:did|have|had|didn['’]t|haven['’]t)\s+you|"
    r"you(?:['’]ve|\s+have)?\s+(?:just\s+|already\s+)?(?:cancell?ed|removed|deleted))\b",
    re.IGNORECASE,
)
_OWN = re.compile(
    r"\b(?:my|mine|our|ours|do\s+i\s+(?:still\s+)?have|am\s+i)\b|"
    r"\b(?:the|that|this|those|these)\s+(?:\w+\s+){0,3}?"
    r"(?:reminders?|lists?|notes?|tasks?|shortcuts?|events?|appointments?|meetings?|goals?|"
    r"timers?|alarms?|drafts?|preferences?|routines?|bookmarks?|files?|folders?)\b|"
    r"\bwhat\s+happened\s+(?:to|with)\s+the\b",
    re.IGNORECASE,
)
# "Is it gone?", "Has the gym been cancelled yet?"; not "Is it safe to eat …".
_PRONOUN = re.compile(
    r"\b(?:it(?!\s+(?:\w+\s+){1,2}?(?:to|that)\b)|that|this|(?:are|were|have)\s+they|those|these|"
    r"yet|already|still)\b",
    re.IGNORECASE,
)

_FIRST_PERSON = re.compile(r"^(?:i|we)\b", re.IGNORECASE)
_FIRST_PERSON_BEFORE = re.compile(
    r"\b(?:i|we)(?:['’]?ve|\s+have)?(?:\s+(?:just|now|already|also|successfully|had|got))*\s*$|"
    r"\b(?:i|we)(?:['’]?ve)?\b.*\band(?:\s+(?:then|also|successfully))*\s*$|"
    r"\b(?:i|we)(?:['’]?ve|\s+have)?\s+(?:had|got|gotten)\b.*$",
    re.IGNORECASE | re.DOTALL,
)
# "Removed.", "Done, deleted it", "Okay — cancelled your reminder".
_REPORT_LEAD = re.compile(
    r"^\W*(?:(?:ok|okay|done|sure|yes|yep|great|got\s+it|all|now|just|already|successfully|"
    r"it['’]?s|that['’]?s)\b\W*)*$",
    re.IGNORECASE,
)
_BARE = re.compile(r"^(?:cancell?ed|removed|deleted)\b", re.IGNORECASE)
_REPORT_OBJECT = re.compile(r"^\W*(?:$|[.!\n]|(?:the|that|this|your|it|them)\b)", re.IGNORECASE)
# "until the stain is removed", "whether it was cancelled"; never "if you look, it was …".
_HYPOTHETICAL = re.compile(
    r"\b(?:if|whether|unless|until|once|before)\s+(?:(?!you\b)[\w'’-]+\s+){0,3}$",
    re.IGNORECASE,
)
_HYPOTHETICAL_CONTRACTED = re.compile(
    r"\b(?:if|whether|unless|until|once|before)\s+(?:it|that|this)['’]s\s+$", re.IGNORECASE
)
_AFTERWARDS = re.compile(
    r"\b(?:after|when)\s+(?:(?!you\b)[\w'’-]+\s+){0,3}$", re.IGNORECASE
)
_COMPLETED = re.compile(r"^(?:was|has|have)\b", re.IGNORECASE)
_STATE_ENDS = re.compile(r"^\s*(?:$|[.!?,\n]|(?:now|already|for\s+you)\b)", re.IGNORECASE)
_STEMS = ("cancel", "remov", "delet")


def _sentences(text: str) -> list[str]:
    return [part for part in _SENTENCE.split(text or "") if part.strip()]


def _is_information(sentence: str) -> bool:
    if _ASKS_HEARTH.search(sentence):
        return False
    asks_to_remove = _JOINED_REQUEST.search(sentence) or _CAN_YOU_REMOVE.search(sentence)
    if asks_to_remove and not _HOW_TO.search(sentence):
        return False
    return any(p.search(sentence) for p in (_EXPLAIN, _YES_NO, _ASK, _COMPOSE))


def asks_for_information(user_text: str) -> bool:
    """A question or writing request, with no sentence that asks for a removal."""
    parts = _sentences(user_text)
    informational = [_is_information(part) for part in parts]
    return any(informational) and all(
        info or not (_REMOVE_VERB.search(part) or _ASKS_HEARTH.search(part))
        for part, info in zip(parts, informational, strict=True)
    )


def asks_how_things_work(user_text: str) -> bool:
    """Every sentence asks how or why something general works; nothing of the person's own."""
    parts = _sentences(user_text)
    return bool(parts) and all(
        _EXPLAIN.search(part) and _is_information(part) and not _OWN.search(part)
        for part in parts
    )


def _clause_before(reply: str, start: int) -> str:
    # Bounded, so a long reply with no punctuation is not rescanned from the top per match.
    window = reply[max(0, start - _CLAUSE_LIMIT) : start]
    end = 0
    for brk in _CLAUSE_BREAK.finditer(window):
        end = brk.end()
    return window[end:]


def says_hearth_did_it(reply: str, match: re.Match[str]) -> bool:
    """"I removed it", or a report that opens with the verb: "Removed your reminder"."""
    if _FIRST_PERSON.search(match.group(0)):
        return True
    before = _clause_before(reply, match.start())
    if _FIRST_PERSON_BEFORE.search(before):
        return True
    bare = _BARE.search(match.group(0))
    if bare is None or not _REPORT_LEAD.search(before):
        return False
    return bool(_REPORT_OBJECT.search(reply[match.start() + bare.end() :]))


def delete_match_is_claim(
    user_text: str, reply: str, match: re.Match[str], *, read_results: Iterable[str] = ()
) -> bool:
    """Whether this "cancelled / removed / deleted" match says Hearth did something."""
    before = _clause_before(reply, match.start())
    if _HYPOTHETICAL.search(before) or _HYPOTHETICAL_CONTRACTED.search(before):
        return False
    if says_hearth_did_it(reply, match):
        return True
    information = asks_for_information(user_text)
    if not information and (
        _REMOVE_VERB.search(user_text or "") or _ASKS_HEARTH.search(user_text or "")
    ):
        return True
    phrase = match.group(0).lower()
    stem = next((s for s in _STEMS if s in phrase), "")
    if stem and any(stem in (content or "").lower() for content in read_results):
        return False  # The calendar, mail or page that was read says so.
    if not information:
        return not (_TOLD_US.search(user_text or "") and not _WISH.search(user_text or ""))
    if any(_COMPOSE.search(part) for part in _sentences(user_text)):
        return False
    if _AFTERWARDS.search(before):
        return False
    completed = bool(_COMPLETED.search(match.group(0)))
    if completed and _REMOVE_VERB.search(user_text):
        return True  # "How do I delete notes.txt?" "notes.txt has been deleted."
    own = (
        _OWN.search(user_text)
        or (_PRONOUN.search(user_text) and any(_YES_NO.search(p) for p in _sentences(user_text)))
        or re.search(r"\byour\b", before + match.group(0), re.IGNORECASE)
    )
    if not own:
        return False
    if completed:
        return True
    # "Your account is deleted after 30 days" explains; "It's cancelled." reports.
    verb = re.search(r"(?:cancell?ed|removed|deleted)", match.group(0), re.IGNORECASE)
    after = reply[match.start() + (verb.end() if verb else 0) :]
    explains = any(_EXPLAIN.search(part) for part in _sentences(user_text))
    return not explains or bool(_STATE_ENDS.search(after))
