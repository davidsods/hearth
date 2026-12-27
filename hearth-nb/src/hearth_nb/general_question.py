"""Is this a general question about email, reminders or calendars? (HEA-591)

"How does email work?" needs no mail tool, so it must not be answered with "I can't send or
search email yet". Only the question shapes listed here count, and any sign that the person
means their own data ("my", "today", "from Sam", "the calendar") or wants something done rules
it out. Getting this wrong the other way would let a model invent events or messages.
"""

from __future__ import annotations

import re

_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
_LEAD = r"^\W*(?:(?:hi|hey|hello|hearth|ok|okay|so|and|also|please|quick\s+question)\b\W*)*"
_CAN_YOU = r"(?:(?:can|could|would)\s+you\s+(?:please\s+)?)?"
_KIND = (
    r"(?:gregorian|julian|lunar|solar|lunisolar|mayan?|aztec|hijri|islamic|hebrew|jewish|"
    r"chinese|persian|ethiopian|roman|liturgical|fiscal|academic|advent)"
)
_TOPIC = (
    r"(?:(?:shared|digital|online|paper|spam|phishing|encrypted|push|" + _KIND + r")\s+)*"
    r"(?:e-?mails?|calendars?|reminders?)"
)
# With no article, "calendar" or "reminders" usually means the person's own ("Why is calendar
# empty?"), so an open "how" or "why" needs a plural, a kind, or "calendar apps".
_OPEN_TOPIC = (
    r"(?:(?:(?:shared|digital|online|paper|spam|phishing|encrypted)\s+)*(?:e-?mails?|calendars)|"
    + _KIND + r"\s+calendars?|an?\s+(?:\w+\s+)?calendar|"
    r"(?:e-?mail|calendar|reminder)\s+(?:apps?|programs?|services?|clients?|invites?|encryption))"
)
# Another product: "How do I share a calendar in Outlook?" is not asking Hearth to do it.
_PRODUCT = (
    r"(?:iphones?|ipads?|ios|androids?|outlook|gmail|google|apple|icloud|windows|macs?|macos|"
    r"thunderbird|exchange|yahoo|alexa|siri|teams|slack|excel|phone)"
)
_OWN_DEVICE = re.compile(
    r"\b(?:my|an?)\s+(iphone|ipad|phone|android|mac|computer|laptop|pc)\b", re.IGNORECASE
)
_HOW_TO = re.compile(
    _LEAD + r"how\s+(?:do|can|could|should|would)\s+(?:i|we|you|people)\s+(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_ON_PRODUCT = re.compile(r"\b(?:in|on|with|using|from)\s+(?:the\s+)?" + _PRODUCT + r"\b", re.IGNORECASE)
_SHAPES = tuple(
    re.compile(_LEAD + _CAN_YOU + shape, re.IGNORECASE)
    for shape in (
        r"(?:how\s+(?:do|does|did)|why\s+(?:do|does|did|is|are|was|were))\s+" + _OPEN_TOPIC + r"\b",
        r"how\s+do\s+(?:the\s+)?reminders\s+work\s+(?:on|in|with)\s+" + _PRODUCT + r"\b",
        r"how\s+(?:long|often|safe|secure|private)\s+(?:do|does|is|are)\s+" + _OPEN_TOPIC + r"\b",
        r"(?:explain|describe)\s+(?:how|why)\s+" + _OPEN_TOPIC + r"\b",
        r"(?:explain|describe)\s+what\s+an?\s+" + _TOPIC + r"\b",
        r"tell\s+me\s+(?:how|why)\s+" + _OPEN_TOPIC + r"\b",
        r"what(?:\s+is|\s+are|['’]s|\s+was)\s+(?:an?\s+|the\s+(?=" + _KIND + r"\b))?" + _TOPIC
        + r"\s*(?:$|[?.!]|for\b|used\b)",
        r"what(?:\s+is|\s+are|['’]s)\s+(?:(?:the\s+)?(?:difference|differences|point|purpose|meaning|"
        r"origin|history)|(?:best|safest)\s+(?:e-?mail|calendar|reminder)\s+"
        r"(?:apps?|programs?|services?|clients?|providers?)|an?\s+(?:good|great|polite|typical))\b",
        r"what\s+(?:does|do)\s+\S+(?:\s+\S+)?\s+(?:mean|stand\s+for)\b",
        r"tell\s+me\s+about\s+(?:the\s+)?(?:history|origins?)\s+of\b",
        r"who\s+(?:invented|created|designed|introduced)\s+(?:the\s+(?=" + _KIND + r"\b))?"
        + _TOPIC + r"\b",
        r"when\s+(?:was|were)\s+(?:the\s+(?=" + _KIND + r"\b))?" + _TOPIC
        + r"\s+(?:first\s+)?(?:invented|created|introduced|adopted)\b",
        r"which\s+(?:countries|cultures|religions|people)\b",
        r"(?:is|are)\s+" + _TOPIC + r"\s+(?:safe|secure|private|encrypted|free|reliable)\b",
        r"(?:write|tell|give)\s+(?:me\s+)?an?\s+(?:\w+\s+)?"
        r"(?:poem|haiku|limerick|story|song|joke|riddle)\s+about\b",
    )
)
_SPECIFIC = re.compile(
    r"\b(?:my|mine|our|ours|your|yours|his|her|hers|their|i|we|us|you|there|"
    r"today|tonight|tomorrow|yesterday|now|(?:this|next|last)\s+\w+|"
    r"(?:mon|tues|wednes|thurs|fri|satur|sun)days?|latest|newest|recent|unread|due|upcoming|"
    r"on|off|working|connected|enabled|available|set\s+up|inbox|empty|missing|gone|late|marked|"
    r"new|shows|showing|says?|saying|looks?|looking|stop(?:s|ped)?|firing|sent|got|came|arrived)\b(?!\s+(?:a\s+)?"
    + _PRODUCT + r"\b)|"
    r"\bme\b|\b(?:mail|messages?)\s+(?:from|to)\b|\be-?mails?\s+(?:from|by|to|with)\b|"
    r"\b(?:the|that|this|these|those)\s+(?:\w+\s+)?"
    r"(?:e-?mails?|calendars?|reminders?|events?|meetings?|appointments?)\b|"
    r"(?<!\bwhat)(?<!\bit)(?<!\bthat)['’]s\b",
    re.IGNORECASE,
)
_CHECK_OWN = re.compile(r"^(?:check|see|read|view|open|look)\b", re.IGNORECASE)
# A capitalised word inside the question is probably a person or a company they deal with.
_NAME = re.compile(r"(?<=[\w,;:'’\"] )[A-Z][a-z]+\b")
_KNOWN_CAPITAL = re.compile(
    r"(?:" + _KIND + r"|" + _PRODUCT + r"|e-?mails?|mail|calendars?|reminders?)$", re.IGNORECASE
)
_BEST_APP = re.compile(r"\bthe\s+((?:best|safest)\s)", re.IGNORECASE)
_THE_KIND = re.compile(r"\bthe\s+(" + _KIND + r"\s+calendars?)\b", re.IGNORECASE)
_HISTORY_OF = re.compile(
    r"\b((?:history|origins?)\s+of)\s+the\s+(e-?mail|calendar)\b", re.IGNORECASE
)
_ALLOWED_WORDS = re.compile(
    _LEAD + r"(?:(?:can|could|would)\s+you\s+(?:please\s+)?)?(?:tell\s+me|write\s+me|give\s+me)\b",
    re.IGNORECASE,
)
# "Answer in one or two sentences.", "Keep it short.", "Thanks!": says how to answer, not what
# to do. The whole sentence must match, so "Reply to Sam in two sentences" does not.
_HOW_TO_ANSWER = re.compile(
    r"^\W*(?:please\s+)?(?:thanks|thank\s+you|"
    r"(?:(?:answer|reply|respond|explain(?:\s+it)?|describe\s+it|keep\s+it|be|make\s+it)\s+)?"
    r"(?:(?:in|with|to|under|at\s+most|no\s+more\s+than|a|an|one|two|three|four|five|\d+|or|and|"
    r"very|just|only|single|short|brief|briefly|concise|simple|simply|plain|clear|clearly|full|"
    r"few|couple|of|the|word|words|sentences?|lines?|paragraphs?|bullets?|bullet\s+points?|"
    r"points?|terms|language|english|please|like\s+i['’]?m\s+(?:five|5))\b[\s,]*)+)\W*$",
    re.IGNORECASE,
)
_ASKS_FOR_ACTION = re.compile(
    r"(?:\band|\bthen|\bor|\bso|[,;:—–])\s+(?:then\s+|also\s+|please\s+|can\s+you\s+|could\s+you\s+)*"
    r"(?:remind|e-?mail|mail|send|add|put|schedule|create|set|book|cancel|delete|remove|check|"
    r"show|read|search|find|list|tell|forward|reply|move|mark|what|when|who|which)\b|"
    r"\bremind\s+me\b",
    re.IGNORECASE,
)


def _general(sentence: str) -> bool:
    text = _OWN_DEVICE.sub(r"\1", sentence)
    text = _HISTORY_OF.sub(r"\1 \2", _BEST_APP.sub(r"\1", _THE_KIND.sub(r"\1", text)))
    if any(not _KNOWN_CAPITAL.match(name) for name in _NAME.findall(text)):
        return False
    if _ASKS_FOR_ACTION.search(text):
        return False
    how_to = _HOW_TO.search(text)
    if how_to:
        rest = how_to["rest"]
        if _CHECK_OWN.search(rest) or not _ON_PRODUCT.search(rest):
            return False
        return not _SPECIFIC.search(re.sub(r"\b(?:on|off|set\s+up)\b", " ", rest))
    if not any(shape.search(text) for shape in _SHAPES):
        return False
    asked = re.sub(_LEAD + _CAN_YOU, "", _ALLOWED_WORDS.sub("", text), flags=re.IGNORECASE)
    return not _SPECIFIC.search(asked)


def user_message_is_general_topic_question(text: str) -> bool:
    """True only when every sentence is a general question that needs no Mail or Calendar."""
    parts = [part for part in _SENTENCE.split(text or "") if part.strip()]
    questions = [part for part in parts if not _HOW_TO_ANSWER.match(part)]
    return bool(questions) and all(_general(part) for part in questions)
