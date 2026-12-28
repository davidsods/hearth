"""Clicking the link or box the user named by its visible text (HEA-658).

The name comes only from the user's message. The page only says which of its own labels match it, and
one match is needed before anything is clicked. ``scope.py`` holds the permission that follows.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from hearth_nb.flags import nb_browser_click_by_name_enabled

_QUOTES = str.maketrans("‘’ʼ´“”", "''''\"\"")
_QUOTED = re.compile(r"\"([^\"]{1,120})\"|'([^']{1,120})'(?!\w)")
_KIND = r"(?:link|button|(?:check ?)?box|radio button|option|tab)"
# Where the name stops. "Sign in" and "Log in" are names, so a bare "in" or "on" doesn't end one.
_END = (
    r"(?=$|[,;:\0]| (?:and|then|so|but)\b| (?:on|in|at|from) (?:the|that|this|\0)"
    r"| to (?:see|find|check|get|read|learn|tell|show|open)\b)"
)
_SENTENCE = re.compile(r"[!?;\n]|\.(?=\s|$)")
# "Click the first box" and "click it" point at something without naming it.
_NOT_A_NAME = re.compile(
    rf"(?:it|them|this|that|one|here|any|all|every|each|some|both|other|(?:the )?(?:first|second|third|last|top|bottom|1st|2nd|3rd))?"
    rf"(?:(?:^| ){_KIND}(?:e?s)?)?"
)

ClickKind = Literal["link", "box", "button"]


@dataclass(frozen=True)
class NamedClick:
    page: str  # The address the user gave before this name.
    words: str  # Their words after "click", up to the end of the sentence.
    quoted: bool = False

    @property
    def name(self) -> str:
        return self.words if self.quoted else re.split(_END, self.words, maxsplit=1)[0].strip()


@dataclass(frozen=True)
class ClickOption:
    kind: ClickKind
    target: str  # A link's address, or a control's ID ("" if Hearth can't use its ID).
    label: str


def _plain(text: str) -> str:
    return " ".join(text.translate(_QUOTES).casefold().split())


def named_clicks(text: str) -> tuple[NamedClick, ...]:
    """What the user commands Hearth to click by name, in order, or nothing if any part is unclear."""
    from hearth_nb.browser.scope import (
        _ACT_ON_ADDRESS, _ACTION_CLAUSE, _INTENT_ADDRESS, _OPEN_THEN_ACT, _PROHIBITION, _mask_intent_address,
        _named_action_urls, page_actions_requested,
    )

    if not nb_browser_click_by_name_enabled() or "click" not in page_actions_requested(text):
        return ()
    body = text.replace("\r", "\n").translate(_QUOTES).lower()
    masked = _INTENT_ADDRESS.sub(_mask_intent_address, body)
    if _PROHIBITION.search(masked):
        return ()
    source = text.replace("\r", "\n").translate(_QUOTES)
    pages = [next(iter(_named_action_urls(match[0])), "") for match in _INTENT_ADDRESS.finditer(source)]
    commands = {match.start(1): match.end(1) for match in _ACT_ON_ADDRESS.finditer(masked) if match[1] == "click"}
    on_address = set(commands)
    if opened := _OPEN_THEN_ACT.search(masked):
        commands.update((match.start(1), match.end(1)) for match in _ACTION_CLAUSE.finditer(masked, opened.end())
                        if match[1] == "click")
    found = []
    for start, end in sorted(commands.items()):
        before = masked.count("\0", 0, start)
        position = before if start in on_address and not before else before - 1
        if not 0 <= position < len(pages) or not pages[position]:
            return ()
        rest = re.sub(r"^\s*(?:on )?(?:the )?", "", masked[end:])
        if rest.startswith("#"):
            continue  # An exact ID has its own rules.
        if quoted := _QUOTED.match(rest):
            found.append(NamedClick(pages[position], _plain(quoted[1] or quoted[2]), quoted=True))
            continue
        click = NamedClick(pages[position], " ".join(_SENTENCE.split(rest, maxsplit=1)[0].split()))
        if _NOT_A_NAME.fullmatch(click.name):
            return ()
        found.append(click)
    return tuple(found)


def matching_options(click: NamedClick, options: Iterable[ClickOption]) -> tuple[ClickOption, ...]:
    """The things on the page this name can mean: whole labels first, then labels that contain the name."""
    labelled = [(option, label) for option in options if (label := _plain(option.label))]
    if click.quoted:
        exact = [(option, label) for option, label in labelled if label == click.words]
    else:
        exact = [(option, label) for option, label in labelled
                 if re.match(rf"{re.escape(label)}(?: {_KIND})?{_END}", click.words)]
    if exact:
        longest = max(len(label) for _, label in exact)
        return tuple(option for option, label in exact if len(label) == longest)
    for name in dict.fromkeys((click.name, re.sub(rf" {_KIND}$", "", click.name))):
        if name and (found := tuple(option for option, label in labelled
                                    if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", label))):
            return found
    return ()


def click_note(name: str, found: tuple[ClickOption, ...]) -> str:
    """What to do about the name, for the model. It holds the user's words and never the page's."""
    name = name.replace('"', "'")[:80]
    if not found:
        return (f'No link or box on this page is called "{name}". '
                "Tell the user that. Don't click something else instead. "
                "Hearth only looked at this page, so don't say the site doesn't have it.")
    if len(found) > 1:
        return (f'{len(found)} things on this page match "{name}". Click none of them. '
                "Tell the user which ones match and ask which one they mean.")
    option = found[0]
    if option.kind == "link":
        return f'One link on this page matches "{name}". To click it, call browser_open with its address from the list.'
    if option.kind == "box":
        if not option.target:
            return f'Hearth can\'t click the "{name}" box, because the page gave it no usable ID. Tell the user.'
        return f'One box on this page matches "{name}". To click it, call browser_click with target #{option.target}'
    return ""  # Buttons get no new permission.
