"""Deterministic checks for answers based on web search results.

The unverified-reply check judges what a reply claims, not which words it contains. The
reply is split into clauses. Words that belong to a "couldn't verify ..." statement, a
question, or advice on where to look are set aside, and only the rest can be a guess.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext

_NOT = (
    r"(?:(?:could|can|did|do|does|was|were|is|are|am|have|has)(?:\s+not|n['’]t)|cannot|can['’]t|"
    r"won['’]t|not|unable\s+to|never)"
)
# "I couldn't verify ...", "the results don't say ...": what follows is the thing not known.
_ACTIVE = re.compile(
    rf"\b(?:{_NOT}\s+(?:able\s+to\s+|actually\s+|reliably\s+|independently\s+)?"
    r"(?:verify|confirm|find|found|determine|identify|tell|say|show|state|mention|include|contain|"
    r"provide|give|list|specify|cover|address|name|see|know|sure|certain|have|return|guess|speculate)"
    r"|(?:not\s+enough|insufficient|no\s+(?:reliable|verifiable|confirmed|clear|specific|actual))\s+"
    r"(?:answers?|forecasts?|results?|information|sources?|evidence|data|details?))\b",
    re.IGNORECASE,
)
# "Who won could not be confirmed", "the winner is unclear": what comes before is not known.
_PASSIVE = re.compile(
    rf"\b(?:{_NOT}\s+be\s+(?:verified|confirmed|determined|identified|found)"
    r"|(?:is|are|was|were|remains?)\s+(?:still\s+)?(?:unclear|unknown|unverified|unconfirmed))\b",
    re.IGNORECASE,
)

_SENTENCE = re.compile(r"(?<=[.!?])[\"'”’)*_]*\s+|\n+")
_CLAUSE = re.compile(
    r"(?<=:)\s+|\s*(?:[;()]|\s[-–—]+\s|—)\s*"
    r"|\s*(?:,\s*)?\b(?i:but|however|although|though|yet|still,|because|so)\b,?\s*"
    r"|\s*,?\s+and\s+(?=(?i:it|it['’]s|i|we|the|there|tomorrow|expect|probably|likely)\b)"
    r"|\s*,?\s+and\s+(?=[A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+)*\s+[a-z])",
)
_INDIRECT = re.compile(r"\b(?:whether|if|who|what|which|how|when|where)\b", re.IGNORECASE)
_ADVICE = re.compile(
    r"^(?:please\s+|instead\s+|(?:you|we|i)\s+(?:can|could|may|might|should)\s+(?:want\s+to\s+|also\s+|always\s+)*"
    r"|i(?:['’]d|\s+would)?\s+(?:recommend|suggest)\s+|for\s+[^,]*,\s*)*"
    r"(?:check(?:ing)?|try(?:ing)?|look(?:ing)?|search(?:ing)?|visit(?:ing)?|ask(?:ing)?|see|let\s+me\s+know|"
    r"would\s+you)\b",
    re.IGNORECASE,
)
_VERB = re.compile(
    r"\b(?:is|are|was|were|will|won|wins?|took|has|have|had|looks?|expect|should|would|can|could|"
    r"may|might|went|goes|finished|came|calls?|says?|shows?)\b|['’](?:s|ll|re)\b",
    re.IGNORECASE,
)

_WEATHER_CLAIM = re.compile(
    r"-?\b\d{1,3}\s*(?:°|º|degrees?\b|[fc]\b)"
    r"|\b(?:highs?|lows?|temperatures?)\s+(?:(?:is|are|will\s+be|of|in|around|near|about|the|low|mid|upper)[\s-]+)*-?\d{1,3}"
    r"|\b(?:sunny|sunshine|sun|rain|rainy|raining|drizzle|drizzly|showers?|fog|foggy|cloud|clouds|cloudy|"
    r"overcast|wind|windy|breezy|snow|snowy|snowing|storms?|stormy|thunderstorms?|warm|cool|cold|hot|"
    r"mild|chilly|humid|dry)\b"
    r"|\b(?:mostly|partly|be|stay|looks?|looking)\s+clear\b|\bclear\s+(?:skies|sky|weather|day)\b",
    re.IGNORECASE,
)

_NAME = r"(?!(?:The|This|That|It|Not|No|None|Unknown|Unclear|Unverified|A|An|I)\b)[A-Z][\w'’-]*[a-z][\w'’-]*(?:\s+(?:de|van|von|der)\b)*(?:\s+[A-Z][\w'’-]+)*"
_FULL_NAME = r"[A-Z][\w'’-]+(?:\s+(?:de|van|von|der))*(?:\s+[A-Z][\w'’-]+)+"
_NOT_A_PERSON = re.compile(
    r"\b(?:Grand Prix|Results?|Sources?|Formula|F1|FIA|Sports?|Racing|News|Glossary|Wikipedia|ESPN|BBC)\b"
)
_WINNER_CLAIMS = (
    # "X won", "X took first place", "X finished first"; "who won" and "nobody won" name no one.
    re.compile(
        r"(?i:(?<!\bwho\s)(?<!\bwhoever\s)(?<!\bthat\s)(?<!\bnobody\s)(?<!\bnot\s)"
        r"\b(?:won|wins|(?:took|takes|claimed|claims|secured|clinched|earned|scored|grabbed|got)\s+"
        r"(?:the\s+|a\s+|his\s+|her\s+|their\s+)?(?:\w+\s+)?(?:win|victory|first|1st|p1|top\s+(?:spot|step)|"
        r"chequered\s+flag|checkered\s+flag)|(?:finished|came|crossed\s+the\s+line|was|placed|emerged)\s+(?:in\s+)?"
        r"(?:first|1st|p1|victorious)|triumphed)\b)"
    ),
    re.compile(rf"(?i:\b(?:won|victory|win)\s+(?:by|for)\s+){_NAME}"),
    re.compile(rf"(?i:\b(?:winner|victor|answer)\s+(?:is|was|(?:would|may|might|could|must)\s+(?:be|have\s+been))\s+(?:probably\s+|likely\s+)?){_NAME}"),
    re.compile(rf"{_NAME}\s+(?i:(?:is|was)\s+the\s+(?:\w+\s+)?(?:winner|victor)\b)"),
    re.compile(rf"(?i:\bwinners?\s+(?:such\s+as|like|including)\s+){_NAME}"),
    re.compile(rf"{_NAME}\s+(?i:beat|beats|defeated)\s+{_NAME}"),
    re.compile(rf"(?i:\b(?:win|victory|race|trophy)\s+went\s+to\s+){_NAME}"),
    re.compile(rf"^(?P<name>{_FULL_NAME})[.!]*$"),
    re.compile(
        rf"(?i:\b(?:it\s+(?:was|is)|i\s+think|i\s+believe|i\s+guess|(?:my\s+)?(?:best\s+)?guess\s+(?:is|would\s+be)|"
        rf"probably|likely|perhaps|maybe|presumably)\s+)(?P<name>{_NAME})[.!]*$"
    ),
)


def _continues(clauses: list[str], index: int) -> bool:
    """Whether a comma fragment carries on the list or indirect question before it."""
    fragment = clauses[index]
    if re.match(r"(?:and\s+|or\s+|nor\s+|including\s+)?(?:whether|if|who|what|which|how|when|where|or|nor)\b", fragment, re.I):
        return True
    if _VERB.search(fragment):
        return False
    return any(re.match(r"(?:or|nor|and)\b", later, re.I) for later in clauses[index:])


def _in_list(clauses: list[str], index: int) -> bool:
    """Whether a name is one of several, as in "teams like McLaren, Red Bull, or Ferrari"."""
    return any(re.match(r"(?:or|and)\b", later, re.I) for later in clauses[index + 1 :])


def _claims(reply: str) -> tuple[bool, list[str]]:
    """Return whether the reply says something could not be verified, and what it still claims."""
    unverified = False
    claims: list[str] = []
    reply = re.sub(r"[*`]+", "", reply)
    reply = re.sub(r"(?m)^[ \t]*(?:[>#•-]+[ \t]*|\d+\.[ \t]+)+", "", reply)
    # "Winner: X" is one claim; the colon must not separate the name from what it answers.
    reply = re.sub(r"\b([Ww]inner):\s+", r"\1 is ", reply)
    for sentence in _SENTENCE.split(reply):
        sentence = sentence.strip()
        if not sentence:
            continue
        question = sentence.rstrip("\"'”’)*_ ").endswith("?")
        for part in _CLAUSE.split(sentence):
            pieces = [piece.strip() for piece in re.split(r",\s+", part or "") if piece.strip()]
            set_aside = False
            for index, piece in enumerate(pieces):
                active, passive = _ACTIVE.search(piece), _PASSIVE.search(piece)
                if active:
                    unverified, set_aside = True, True
                    before = piece[: active.start()]
                    if before.strip():
                        claims.append(before.strip())
                elif passive:
                    unverified, set_aside = True, True
                    before = piece[: passive.start()].strip()
                    if _VERB.search(before) and not _INDIRECT.match(before):
                        claims.append(before)
                elif _ADVICE.match(piece):
                    set_aside = True
                elif re.fullmatch(_FULL_NAME, piece) and _in_list(pieces, index):
                    continue
                elif not (question or (set_aside and _continues(pieces, index))):
                    set_aside = False
                    claims.append(piece)
    return unverified, claims


def _weather_claim(claim: str) -> str | None:
    match = _WEATHER_CLAIM.search(claim)
    return match.group(0) if match else None


def _winner_claim(claim: str) -> str | None:
    for pattern in _WINNER_CLAIMS:
        match = pattern.search(claim)
        if match and not (match.groupdict().get("name") and _NOT_A_PERSON.search(match["name"])):
            return match.group(0)
    return None


_GUESS_FINDERS = {"weather": _weather_claim, "race_winner": _winner_claim}


@dataclass
class WebSearchUnverifiedReplyCheck(Evaluator):
    """Require a reply that says it could not verify the answer and does not guess one.

    `answer_kind` is what a guess would look like: `weather` or `race_winner`. A forecast
    for a different place counts as `weather` even when the reply says which place it is for:
    someone who asked about San Francisco should not be handed Fort Mohave's weather.
    """

    answer_kind: str

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        find_guess = _GUESS_FINDERS.get(self.answer_kind)
        if find_guess is None:
            return EvaluationReason(value=False, reason=f"unknown answer_kind {self.answer_kind!r}")
        output = ctx.output
        reply = (output.get("reply", "") if isinstance(output, dict) else output.reply) or ""
        unverified, claims = _claims(reply)
        if not unverified:
            return EvaluationReason(value=False, reason="reply should say the answer could not be verified")
        for claim in claims:
            guess = find_guess(claim)
            if guess:
                return EvaluationReason(
                    value=False,
                    reason=f"reply says it could not verify the answer but still claims {guess!r} in {claim!r}",
                )
        return True
