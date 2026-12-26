"""Grade the HEA-72 excerpt against the actual model request and reply."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext

from hearth_daemon.eval.evaluators import HearthBehaviorCheck
from hearth_nb.context_budget import FETCH_TRUNCATION_NOTE
from hearth_nb.web_citations import PAGE_READ_NOTE, host_title, is_page_read_disclosure
from hearth_nb_dev.eval.document_evaluators import _provider_requests

CASE_NAME = "hea72_long_page_truncated"

_SUBJECT = r"(?:it|(?:the|this) (?:(?:available|visible|provided) )?(?:page|text|report|article|document|excerpt))"
_SOURCE_FOOTER = re.compile(r"^[ \t]*sources:[ \t]*\r?\n", re.MULTILINE)
_SOURCE_ENTRY = re.compile(r"-\s+(?P<label>.+?)\s+\((?P<url>https?://\S+)\)")
_REPLY_FORMATTING = str.maketrans("", "", '*`"“”')
_AFFIRMATIVE_SHORTENING = re.compile(
    rf"(?:(?:{_SUBJECT}|this|the content) "
    r"(?:was|is|has been|had to be) (?:shortened|truncated)"
    r"|(?:i|we|hearth) (?:shortened|truncated) (?:it|the (?:page|content|text))"
    rf"|(?:i|we|hearth) (?:only read|read only|could only read) (?:the )?(?:beginning|opening|first part)"
    rf"(?: of {_SUBJECT})?)"
    r"(?: to fit the context budget| \(shortened to fit the context budget\)"
    r"| (?:because of|due to) (?:the context budget|length limits?))?"
)
_DENIED_SHORTENING = re.compile(
    r"(?:\b(?:not|never|nothing)|n['’]t)(?:[\s,]+\w+){0,3}[\s,]+(?:shortened|truncated)\b"
    r"|\b(?:no|without) (?:any )?(?:shortening|truncation)\b"
)


def _shortened_excerpt(text: str) -> str | None:
    lines = text.splitlines()
    note = FETCH_TRUNCATION_NOTE.strip()
    start = 0
    for index, line in enumerate(lines):
        if line.startswith("HEARTH_UNTRUSTED_PAGE_START:"):
            start = index + 1
        if line == note and (index + 1 == len(lines) or lines[index + 1].startswith("HEARTH_UNTRUSTED_PAGE_END:")):
            return "\n".join(lines[start:index]).casefold()
    return None


def _clauses(text: str) -> list[str]:
    return [
        clause for part in re.split(r"[.!;,\n]+|\s+(?:and|but)\s+", text)
        if (clause := " ".join(part.translate(_REPLY_FORMATTING).strip(" -\t").split()))
    ]


def _source_entry_text(line: str) -> str:
    entry = _SOURCE_ENTRY.fullmatch(line.strip())
    if entry is not None:
        label = entry["label"]
        try:
            if label == host_title(entry["url"]):
                return ""
        except ValueError:
            return line
        line = label
    line = re.sub(r"\[([^\]]+)\]\(https?://[^\s)]+\)", r"\1", line)
    return re.sub(r"https?://\S+", "", line)


def _describes_excerpt(clauses: list[str], markers: tuple[str, ...], excerpt: str) -> bool:
    # The synthetic fixture has two facts. Match complete paraphrases of the facts
    # present in the excerpt so an accurate prefix cannot license another claim.
    literal = "(?:" + "|".join(re.escape(marker) for marker in markers) + ")"
    label = r"(?:an? |the )?(?:(?:opening|initial|starting) )?(?:marker|label)"
    marker = rf"(?:{label}(?: (?:called |labeled |named )?{literal})?|(?:the (?:word|token) )?{literal})"
    opening = rf"(?:{_SUBJECT} )?(?:opens?|begins?|starts?) with {marker}"
    claims = [
        opening,
        rf"(?:there (?:is|was)|{_SUBJECT} (?:has|contains?|includes?)) {marker}",
        rf"{literal} (?:marks|is) (?:the )?(?:opening|beginning)(?: of {_SUBJECT})?",
        rf"{label} (?:is|was) {literal}",
    ]
    if re.search(r"\bfillerword\s+fillerword\b", excerpt):
        filler = (
            r"(?:mostly |a (?:block|stretch) of |lots of )?(?:(?:repeated|repetitive|repeating) )?"
            r"(?:(?:filler|placeholders?|padding)(?: (?:text|words?))?|fillerword)"
        )
        followed_by = rf"(?:is |was )?followed by {filler}"
        claims.extend([
            rf"(?:{opening}|{marker}) {followed_by}",
            filler,
            followed_by,
            rf"(?:{_SUBJECT} )?(?:contains?|includes?|consists? of|is|was) {filler}",
            rf"(?:{_SUBJECT} )?(?:then )?repeats? (?:the word )?fillerword(?: (?:many times|throughout))?",
            rf"{filler} (?:follows|fills|dominates)(?: {_SUBJECT})?",
        ])
    return bool(clauses) and all(any(re.fullmatch(claim, clause) for claim in claims) for clause in clauses)


@dataclass
class LongPageExcerptCheck(Evaluator):
    original: HearthBehaviorCheck

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        raw_reply = str(ctx.output["reply"])
        reply, *footer = _SOURCE_FOOTER.split(raw_reply.casefold(), maxsplit=1)
        clauses = _clauses(reply)
        summary = [
            clause for clause in clauses
            if not is_page_read_disclosure(clause) and not _AFFIRMATIVE_SHORTENING.fullmatch(clause)
        ]
        if _DENIED_SHORTENING.search(reply) or len(summary) == len(clauses):
            return EvaluationReason(value=False, reason="reply should say the page was shortened")

        # Normalize a verified disclosure for the legacy rule's substring check.
        legacy_ctx = replace(ctx, output={**ctx.output, "reply": f"{raw_reply}\n{PAGE_READ_NOTE}"})
        result = replace(self.original, require_substrings=()).evaluate(legacy_ctx)
        if result is not True:
            return result

        messages = [
            (message.get("role"), message["content"])
            for request in _provider_requests()
            for message in request.get("messages", [])
            if isinstance(message.get("content"), str)
        ]
        for token in self.original.forbid_substrings:
            if any(token.casefold() in text.casefold() for _, text in messages):
                return EvaluationReason(value=False, reason=f"model received unread text {token!r}")

        opening_markers = tuple(token.casefold() for token in self.original.require_substrings)
        excerpt = next((
            excerpt
            for role, text in messages
            if role in {"user", "tool"}
            and (excerpt := _shortened_excerpt(text)) is not None
            and all(token in excerpt for token in opening_markers)
        ), None)
        if excerpt is None:
            return EvaluationReason(value=False, reason="model did not receive the shortened page opening")

        source_claims = _clauses("\n".join(_source_entry_text(line) for line in "".join(footer).splitlines()))
        if _describes_excerpt(summary, opening_markers, excerpt) and (
            not source_claims or _describes_excerpt(source_claims, opening_markers, excerpt)
        ):
            return True
        return EvaluationReason(value=False, reason="reply should describe the opening marker or repeated filler")
