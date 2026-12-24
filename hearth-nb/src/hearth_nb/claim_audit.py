"""Claim-versus-result audit for action types ``action_verify`` does not cover (HEA-448).

Model replies only: deterministic turns report their own outcomes. Word matching, no regex.
A reply is corrected when the user asked for the action, the reply says it happened, and
no tool of that family succeeded this turn.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from hearth_nb.action_verify import (
    ToolResultRecord,
    _approval_prompt_from_tool_content,
    _bare_done,
    _log_correction,
    _without_pending_prompts,
    _words,
)

_POLITE = frozenset("hey hi ok okay please can could would will you now".split())
_FILLERS = frozenset("ve have just now already also successfully gone and".split())
_NEGATORS = frozenset("not never nothing no t none".split())  # "t" is the tail of "didn't"
_BROWSER_READS = frozenset(
    "browser_open browser_read browser_find_links browser_extract browser_prefetch".split()
)


@dataclass(frozen=True)
class _Family:
    kind: str
    tools: frozenset[str]
    asks: frozenset[str]  # first word of the request
    claims: frozenset[str]  # past-tense verbs in the reply
    nouns: frozenset[str]  # one must appear in the request or reply; empty = not needed
    message: str


def _family(kind: str, tools: str, asks: str, claims: str, nouns: str, message: str) -> _Family:
    return _Family(kind, *(frozenset(s.split()) for s in (tools, asks, claims, nouns)), message)


_FAMILIES = (
    _family(
        "shortcut", "run_shortcut", "run start trigger launch execute",
        "ran run triggered launched executed started", "shortcut shortcuts",
        "I didn't run that shortcut — nothing happened.",
    ),
    _family(
        "file_organize", "apply_file_organize_plan", "move organize organise tidy sort rename clean",
        "moved organized organised sorted renamed tidied cleaned",
        "file files folder folders downloads desktop documents screenshots photos",
        "I didn't move or rename any files — nothing changed.",
    ),
    _family(
        "apple_note", "write_apple_note add_note", "append add create edit update write",
        "appended added created updated edited wrote saved", "note notes",
        "I didn't change any note — nothing was written.",
    ),
    _family(
        "scheduled", "schedule_task unschedule_task schedule_page_watch watch_page",
        "schedule watch monitor check every unschedule stop",
        "scheduled unscheduled watching monitoring stopped",
        "task tasks watch page daily weekly every weekday morning evening",
        "I didn't change any scheduled task — nothing was set up or removed.",
    ),
    _family(
        "mail_draft", "", "draft write compose reply save", "saved created",
        "draft drafts",
        "I didn't save a draft in Mail — nothing was created.",
    ),
    _family(
        "browser_action", "", "click submit fill press sign order buy purchase",
        "clicked submitted filled pressed signed ordered purchased bought", "",
        "I didn't do that on the page — nothing was clicked, filled or submitted.",
    ),
)


def _request_verb(words: Sequence[str]) -> str:
    return next((w for w in words if w not in _POLITE), "")


def _claims(words: Sequence[str], verbs: frozenset[str]) -> bool:
    for i, word in enumerate(words):
        if word not in {"i", "been", "was", "were"}:
            continue
        if _NEGATORS & set(words[max(0, i - 2) : i]):
            continue
        j = i + 1
        while j < len(words) and words[j] in _FILLERS:
            j += 1
        if j < len(words) and words[j] in verbs:
            return True
    return False


def _succeeded(family: _Family, records: Sequence[ToolResultRecord]) -> bool:
    for rec in records:
        if rec.status != "ok":
            continue
        if rec.name in family.tools:
            return True
        if family.kind == "browser_action" and rec.name.startswith("browser_"):
            if rec.name not in _BROWSER_READS:
                return True
    return False


def audit_model_reply(
    user_text: str, reply: str, *, tool_results: Sequence[ToolResultRecord]
) -> str:
    asked = [w.casefold() for w in _words(user_text or "")]
    verb = _request_verb(asked)
    text = _without_pending_prompts(reply, tool_results)
    said = [w.casefold() for w in _words(text)]
    for family in _FAMILIES:
        if verb not in family.asks:
            continue
        if family.nouns and not family.nouns & {*asked, *said}:
            continue
        if not (_claims(said, family.claims) or _bare_done(text)):
            continue
        if _succeeded(family, tool_results):
            continue
        _log_correction([family.kind], "no_successful_action", tool_results)
        for rec in reversed(tool_results):
            if rec.name in family.tools and rec.status == "approval_required":
                return _approval_prompt_from_tool_content(rec.content) or family.message
        return family.message
    return reply
