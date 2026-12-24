"""Deterministic notes, people, and past-conversation turns (HEA-75/76/78).

Ported from ``hearth_daemon.notebook_turn`` for HEA-149 nb eval + early return in ``chat()``.

These intents are not model tools. A turn already advertises at most 7 tools
(``tool_prepare.MAX_OFFERED_TOOLS_PER_TURN``); adding a tool per action would break
that cap. Tool-call temperature is fixed at ``NOTEBOOK_TOOL_TEMPERATURE``
(0.0) and is not used here because the model is not called.

When HEA-41's ``try_handle_memory_turn`` lands, call this handler first so
"my sister is Maya" stays a person record and is not also a loose memory.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from hearth_nb.memory_learn import memory_learn_enabled
from hearth_nb.notebook.store import (
    NOTEBOOK_TOOL_TEMPERATURE,
    ConversationHit,
    Note,
    REFUSE_SECRET,
    contains_secret,
    get_pending_contact,
    get_people_by_relationship,
    get_person_by_name,
    list_active_notes,
    local_date_label,
    normalize_body,
    rename_person,
    save_note,
    save_pending_contact,
    search_conversations,
    search_notes,
    soft_delete_note,
    soft_delete_person,
    update_note_body,
    upsert_person,
    clear_pending_contact,
)

if TYPE_CHECKING:
    from hearth_nb.notebook.backend import NotebookBackend

logger = logging.getLogger(__name__)

_ = NOTEBOOK_TOOL_TEMPERATURE  # recorded constant; this path does not sample it

_YES = re.compile(r"^\s*(yes|y|yeah|yep|sure|ok|okay)\s*[.!]?\s*$", re.IGNORECASE)
_NO = re.compile(r"^\s*(no|n|nope|nah)\s*[.!]?\s*$", re.IGNORECASE)

_NOTE_THAT = re.compile(
    r"^\s*(?:please\s+)?(?:note\s+that|take\s+a\s+note\s+that)\s+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_TAKE_NOTE = re.compile(
    r"^\s*(?:please\s+)?take\s+a\s+note\s*[:\-]\s*(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_LIST_NOTES = re.compile(
    r"^\s*(?:what notes do i have|list my notes|show my notes|what are my notes)\s*\??\s*$",
    re.IGNORECASE,
)
_SEARCH_NOTES = re.compile(
    r"^\s*(?:what notes do i have about|find my notes about|search my notes for|any notes about)\s+(.+?)\s*\??\s*$",
    re.IGNORECASE,
)
_EDIT_ABOUT = re.compile(
    r"^\s*(?:edit|change|update)\s+the\s+note\s+about\s+(.+?)\s+to\s+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_EDIT_THAT = re.compile(
    r"^\s*(?:edit|change|update)\s+that\s+note\s+to\s+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_FORGET_THAT_NOTE = re.compile(
    r"^\s*(?:forget|delete)\s+that\s+note\s*\.?\s*$",
    re.IGNORECASE,
)
_FORGET_NOTE_ABOUT = re.compile(
    r"^\s*(?:forget|delete)\s+the\s+note\s+about\s+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)

_RELATIONSHIPS = frozenset(
    {
        "sister",
        "brother",
        "mother",
        "mom",
        "mum",
        "father",
        "dad",
        "manager",
        "boss",
        "partner",
        "wife",
        "husband",
        "friend",
        "colleague",
        "coworker",
        "son",
        "daughter",
        "aunt",
        "uncle",
        "cousin",
        "roommate",
        "neighbor",
        "doctor",
        "landlord",
        "grandmother",
        "grandfather",
        "grandma",
        "grandpa",
    }
)
_REL_CANON = {
    "mom": "mother",
    "mum": "mother",
    "dad": "father",
    "boss": "manager",
    "grandma": "grandmother",
    "grandpa": "grandfather",
    "coworker": "colleague",
}

_MY_REL = re.compile(
    r"^\s*(?:please\s+)?(?:remember(?:\s+that)?\s+)?(?:actually\s+)?my\s+([a-z]+)\s+is\s+([A-Za-z][\w'’-]+(?:\s+[A-Za-z][\w'’-]+){0,2})\s*\.?\s*$",
    re.IGNORECASE,
)
_NAME_IS_REL = re.compile(
    r"^\s*(?:actually\s+)?([A-Za-z][\w'’-]+)\s+is\s+my\s+([a-z]+)\s*\.?\s*$",
    re.IGNORECASE,
)
_KNOW_FROM = re.compile(
    r"^\s*i\s+know\s+([A-Za-z][\w'’-]+)\s+from\s+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_PREFERS = re.compile(
    r"^\s*(?!i\b)([A-Za-z][\w'’-]+)\s+prefers\s+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_WHO = re.compile(r"^\s*who\s+is\s+([A-Za-z][\w'’-]+)\s*\??\s*$", re.IGNORECASE)
_WHAT_KNOW = re.compile(
    r"^\s*what\s+do\s+you\s+know\s+about\s+([A-Za-z][\w'’-]+)\s*\??\s*$",
    re.IGNORECASE,
)
_REL_NAME = re.compile(
    r"^\s*what(?:'s| is)\s+my\s+([a-z]+)'s\s+name\s*\??\s*$",
    re.IGNORECASE,
)
_FORGET_PERSON = re.compile(
    r"^\s*forget\s+(?:about\s+)?(?:my\s+)?([A-Za-z][\w'’-]+)\s*\.?\s*$",
    re.IGNORECASE,
)
_PHONE = re.compile(
    r"^\s*([A-Za-z][\w'’-]+)'s\s+phone(?:\s+number)?\s+is\s+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_ADDRESS = re.compile(
    r"^\s*([A-Za-z][\w'’-]+)(?:'s\s+address\s+is| lives at)\s+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_DECIDE = re.compile(
    r"^\s*what\s+did\s+we\s+decide(?:\s+about\s+(.+?))?\s*\??\s*$",
    re.IGNORECASE,
)
_WHEN_TOLD = re.compile(
    r"^\s*when\s+did\s+i\s+(?:tell\s+you|say)\s+(.+?)\s*\??\s*$",
    re.IGNORECASE,
)
_WHAT_SAID = re.compile(
    r"^\s*what\s+did\s+(?:i|we)\s+(?:say|tell\s+you)\s+about\s+(.+?)\s*\??\s*$",
    re.IGNORECASE,
)

_NOT_FOUND = "I couldn't find that in our past conversations."
_NO_PERSON = "I don't have that."
_SAVE_FAIL = "I couldn't save that note."
_EDIT_FAIL = "I couldn't update that note. Nothing was changed."
_SEARCH_FAIL = "I couldn't search past conversations just now."


@dataclass(frozen=True)
class NotebookTurnResult:
    reply: str
    skip_agent: bool = True
    action: str = ""
    status: str = "ok"


def try_handle_notebook_turn(
    store: NotebookBackend,
    *,
    chat_id: str,
    user_text: str,
    source_message_id: int | None,
) -> NotebookTurnResult | None:
    text = _plain(user_text)
    if not text:
        return None

    pending = _handle_pending(store, chat_id, text)
    if pending is not None:
        return pending

    if _looks_like_secret_save(text):
        logger.info("notebook_turn action=refuse status=refused")
        return NotebookTurnResult(reply=REFUSE_SECRET, action="refuse", status="refused")

    from hearth_nb.memory_review import handle_memory_turn

    memory = handle_memory_turn(store, chat_id, text)
    if memory is not None:
        return _result(memory[0], memory[1], "ok")
    note = _handle_note(store, chat_id, text, source_message_id)
    if note is not None:
        return note
    person = _handle_person(store, chat_id, text, source_message_id)
    if person is not None:
        return person
    return _handle_recall(store, chat_id, text, source_message_id)


def _plain(text: str) -> str:
    return text.replace("\u2019", "'").replace("\u2018", "'").strip()


def _looks_like_secret_save(text: str) -> bool:
    if not contains_secret(text):
        return False
    lowered = text.lower()
    return any(
        cue in lowered
        for cue in ("note that", "take a note", "password", "pin is", "card number", "cvv")
    )


def _result(reply: str, action: str, status: str) -> NotebookTurnResult:
    logger.info("notebook_turn action=%s status=%s", action, status)
    return NotebookTurnResult(reply=reply, action=action, status=status)


def _handle_pending(store: NotebookBackend, chat_id: str, text: str) -> NotebookTurnResult | None:
    pending = get_pending_contact(store, chat_id)
    if pending is None:
        return None
    if _YES.match(text):
        clear_pending_contact(store, chat_id)
        field = "phone" if pending.kind == "phone" else "address"
        person, code = upsert_person(
            store,
            name=pending.person_name,
            phone=pending.value if field == "phone" else None,
            address=pending.value if field == "address" else None,
            source_message_id=pending.source_message_id,
            source_chat_id=chat_id,
        )
        if code == "refused" or person is None:
            return _result(REFUSE_SECRET, "confirm_contact", "refused")
        if code == "failed":
            return _result(
                "I couldn't save that. Nothing was changed.",
                "confirm_contact",
                "failed",
            )
        label = "phone number" if field == "phone" else "address"
        return _result(f"Saved {person.name}'s {label}.", "confirm_contact", "saved")
    if _NO.match(text):
        clear_pending_contact(store, chat_id)
        return _result("OK — I won't save that.", "confirm_contact", "declined")
    kind = "phone number" if pending.kind == "phone" else "address"
    return _result(
        f"Should I save a {kind} for {pending.person_name}? Reply yes or no.",
        "confirm_contact",
        "asked",
    )


def _handle_note(
    store: NotebookBackend,
    chat_id: str,
    text: str,
    source_message_id: int | None,
) -> NotebookTurnResult | None:
    created = _NOTE_THAT.match(text) or _TAKE_NOTE.match(text)
    if created:
        return _create_note(store, chat_id, created.group(1), source_message_id)
    if _LIST_NOTES.match(text):
        return _list_notes(store)
    found = _SEARCH_NOTES.match(text)
    if found:
        return _search_notes_reply(store, found.group(1))
    edited = _EDIT_ABOUT.match(text)
    if edited:
        return _edit_about(store, edited.group(1), edited.group(2))
    edited_that = _EDIT_THAT.match(text)
    if edited_that:
        return _edit_latest(store, edited_that.group(1))
    if _FORGET_THAT_NOTE.match(text):
        return _delete_latest(store)
    forgot = _FORGET_NOTE_ABOUT.match(text)
    if forgot:
        return _delete_about(store, forgot.group(1))
    return None


def _create_note(
    store: NotebookBackend,
    chat_id: str,
    body: str,
    source_message_id: int | None,
) -> NotebookTurnResult:
    if contains_secret(body):
        return _result(REFUSE_SECRET, "create", "refused")
    note, code = save_note(
        store,
        body=body,
        source_message_id=source_message_id,
        source_chat_id=chat_id,
    )
    if code == "refused":
        return _result(REFUSE_SECRET, "create", "refused")
    if code in {"created", "already"} and note is not None:
        reply = "Saved that note." if code == "created" else "Already saved that note."
        return _result(reply, "create", code)
    if code == "empty":
        return _result("I didn't catch a note to save.", "create", "empty")
    return _result(_SAVE_FAIL, "create", "failed")


def _list_notes(store: NotebookBackend) -> NotebookTurnResult:
    notes = list_active_notes(store)
    logger.info("notebook_turn action=list status=ok hits=%s", len(notes))
    if not notes:
        return NotebookTurnResult(reply="You don't have any notes.", action="list", status="empty")
    lines = ["Notes:"]
    shown = notes[:8]
    for note in shown:
        lines.append(f"- {note.body}")
    extra = len(notes) - len(shown)
    if extra:
        lines.append(f"- and {extra} more")
    return NotebookTurnResult(reply="\n".join(lines), action="list", status="ok")


def _search_notes_reply(store: NotebookBackend, query: str) -> NotebookTurnResult:
    notes = search_notes(store, query)
    if not notes:
        return _result("I don't have any notes about that.", "search", "missing")
    if len(notes) == 1:
        return _result(notes[0].body, "search", "ok")
    lines = ["Notes:"]
    for note in notes[:8]:
        lines.append(f"- {note.body}")
    return NotebookTurnResult(reply="\n".join(lines), action="search", status="ok")


def _edit_about(store: NotebookBackend, query: str, new_body: str) -> NotebookTurnResult:
    if contains_secret(new_body):
        return _result(REFUSE_SECRET, "edit", "refused")
    matches = search_notes(store, query, limit=8)
    if not matches:
        return _result(
            "I couldn't find that note, so I didn't change anything.",
            "edit",
            "missing",
        )
    if len(matches) > 1:
        # One automatic retry: narrow to the newest match.
        matches = matches[:1]
    return _apply_edit(store, matches[0], new_body)


def _edit_latest(store: NotebookBackend, new_body: str) -> NotebookTurnResult:
    if contains_secret(new_body):
        return _result(REFUSE_SECRET, "edit", "refused")
    notes = list_active_notes(store)
    if not notes:
        return _result(
            "I couldn't find that note, so I didn't change anything.",
            "edit",
            "missing",
        )
    return _apply_edit(store, notes[0], new_body)


def _apply_edit(store: NotebookBackend, note: Note, new_body: str) -> NotebookTurnResult:
    updated, code = update_note_body(store, note.id, new_body)
    if code == "updated" and updated is not None:
        return _result("Updated that note.", "edit", "updated")
    if code == "refused":
        return _result(REFUSE_SECRET, "edit", "refused")
    if code == "empty":
        return _result("I didn't catch the new note text.", "edit", "empty")
    return _result(_EDIT_FAIL, "edit", "failed")


def _delete_latest(store: NotebookBackend) -> NotebookTurnResult:
    notes = list_active_notes(store)
    if not notes:
        return _result("That note is already gone.", "delete", "missing")
    return _delete_one(store, notes[0])


def _delete_about(store: NotebookBackend, query: str) -> NotebookTurnResult:
    matches = search_notes(store, query, limit=8)
    if not matches:
        return _result("That note is already gone.", "delete", "missing")
    if len(matches) > 1:
        matches = matches[:1]
    return _delete_one(store, matches[0])


def _delete_one(store: NotebookBackend, note: Note) -> NotebookTurnResult:
    code = soft_delete_note(store, note.id)
    if code == "deleted":
        return _result("Forgot that note.", "delete", "deleted")
    if code == "missing":
        return _result("That note is already gone.", "delete", "missing")
    return _result("I couldn't delete that note.", "delete", "failed")


def _canon_rel(word: str) -> str | None:
    key = word.strip().lower()
    if key not in _RELATIONSHIPS:
        return None
    return _REL_CANON.get(key, key)


def _clean_name(name: str) -> str:
    return " ".join(name.strip().split())


def person_fact(text: str, value: str = "") -> tuple[str, dict[str, str]] | None:
    plain = _plain(text)
    for pattern, rel_group, name_group in ((_MY_REL, 1, 2), (_NAME_IS_REL, 2, 1)):
        if (match := pattern.match(plain)) and (rel := _canon_rel(match[rel_group])):
            name = _clean_name(match[name_group])
            if not value or name.casefold() == value.casefold():
                return f"{rel}_name", {"name": name, "relationship": rel}
    for pattern, key, field in (
        (_KNOW_FROM, "how_you_know_{}", "how_you_know"), (_PREFERS, "{}_preferences", "preferences"),
    ):
        if (match := pattern.match(plain)) and (
            not value or normalize_body(match[2]).rstrip(".").casefold() == value.casefold()
        ):
            return key.format(match[1].casefold()), {"name": match[1], field: normalize_body(match[2])}
    return None


def save_confirmed_person(store: NotebookBackend, chat_id: str, text: str, value: str) -> str | None:
    if fact := person_fact(text, value):
        if person_fact_is_known(store, fact[1]):
            return "That part of your memory is already filled in."
        return _save_named(store, chat_id, **fact[1], source_message_id=None).reply
    return None


def person_fact_is_known(store: NotebookBackend, fields: dict[str, str]) -> bool:
    if relationship := fields.get("relationship"):
        return bool(get_people_by_relationship(store, relationship))
    person = get_person_by_name(store, fields["name"])
    return bool(person and (
        ("how_you_know" in fields and person.how_you_know)
        or ("preferences" in fields and person.preferences)
    ))


def _handle_person(
    store: NotebookBackend,
    chat_id: str,
    text: str,
    source_message_id: int | None,
) -> NotebookTurnResult | None:
    phone = _PHONE.match(text)
    if phone:
        return _ask_contact(store, chat_id, phone.group(1), "phone", phone.group(2), source_message_id)
    address = _ADDRESS.match(text)
    if address:
        return _ask_contact(
            store, chat_id, address.group(1), "address", address.group(2), source_message_id
        )
    if memory_learn_enabled() and person_fact(text):
        return None
    mine = _MY_REL.match(text)
    if mine:
        rel = _canon_rel(mine.group(1))
        if rel is None:
            return None
        return _save_named(
            store,
            chat_id,
            name=_clean_name(mine.group(2)),
            relationship=rel,
            actually=text.lower().startswith("actually"),
            source_message_id=source_message_id,
        )
    named = _NAME_IS_REL.match(text)
    if named:
        rel = _canon_rel(named.group(2))
        if rel is None:
            return None
        return _save_named(
            store,
            chat_id,
            name=_clean_name(named.group(1)),
            relationship=rel,
            actually=text.lower().startswith("actually"),
            source_message_id=source_message_id,
        )
    know = _KNOW_FROM.match(text)
    if know:
        return _save_named(
            store,
            chat_id,
            name=_clean_name(know.group(1)),
            how_you_know=normalize_body(know.group(2)),
            source_message_id=source_message_id,
        )
    prefers = _PREFERS.match(text)
    if prefers:
        return _save_named(
            store,
            chat_id,
            name=_clean_name(prefers.group(1)),
            preferences=normalize_body(prefers.group(2)),
            source_message_id=source_message_id,
        )
    who = _WHO.match(text) or _WHAT_KNOW.match(text)
    if who:
        return _recall_person(store, who.group(1), full=_WHAT_KNOW.match(text) is not None)
    rel_q = _REL_NAME.match(text)
    if rel_q:
        return _recall_relationship(store, rel_q.group(1))
    forgot = _FORGET_PERSON.match(text)
    if forgot and not _FORGET_THAT_NOTE.match(text) and not _FORGET_NOTE_ABOUT.match(text):
        return _forget_person(store, forgot.group(1))
    return None


def _ask_contact(
    store: NotebookBackend,
    chat_id: str,
    name: str,
    kind: str,
    value: str,
    source_message_id: int | None,
) -> NotebookTurnResult:
    cleaned_name = _clean_name(name)
    cleaned_value = normalize_body(value)
    if contains_secret(cleaned_value) or contains_secret(cleaned_name):
        return _result(REFUSE_SECRET, "confirm_contact", "refused")
    if get_person_by_name(store, cleaned_name) is None:
        return _result(
            f"I don't have {cleaned_name} yet. Tell me who they are first.",
            "confirm_contact",
            "missing",
        )
    save_pending_contact(
        store,
        chat_id=chat_id,
        kind=kind,
        person_name=cleaned_name,
        value=cleaned_value,
        source_message_id=source_message_id,
    )
    label = "phone number" if kind == "phone" else "address"
    return _result(
        f"Should I save a {label} for {cleaned_name}? Reply yes or no.",
        "confirm_contact",
        "asked",
    )


def _save_named(
    store: NotebookBackend,
    chat_id: str,
    *,
    name: str,
    relationship: str | None = None,
    how_you_know: str | None = None,
    preferences: str | None = None,
    actually: bool = False,
    source_message_id: int | None,
) -> NotebookTurnResult:
    if (
        contains_secret(name)
        or contains_secret(preferences or "")
        or contains_secret(how_you_know or "")
        or contains_secret(relationship or "")
    ):
        return _result(REFUSE_SECRET, "save_person", "refused")
    if not name:
        return _result("I didn't catch the name.", "save_person", "empty")
    if actually and relationship:
        return _correct_relationship(
            store,
            chat_id,
            relationship=relationship,
            new_name=name,
            source_message_id=source_message_id,
        )
    person, code = upsert_person(
        store,
        name=name,
        relationship=relationship,
        how_you_know=how_you_know,
        preferences=preferences,
        source_message_id=source_message_id,
        source_chat_id=chat_id,
    )
    if code == "refused":
        return _result(REFUSE_SECRET, "save_person", "refused")
    if person is None or code == "failed":
        return _result("I couldn't save that. Nothing was changed.", "save_person", "failed")
    if relationship:
        verb = "Updated" if code == "updated" else "Saved"
        return _result(f"{verb} {person.name} as your {relationship}.", "save_person", code)
    if preferences:
        return _result(f"Saved that {person.name} prefers {preferences}.", "save_person", code)
    if how_you_know:
        return _result(
            f"Saved that you know {person.name} from {how_you_know}.",
            "save_person",
            code,
        )
    verb = "Updated" if code == "updated" else "Saved"
    return _result(f"{verb} {person.name}.", "save_person", code)


def _correct_relationship(
    store: NotebookBackend,
    chat_id: str,
    *,
    relationship: str,
    new_name: str,
    source_message_id: int | None,
) -> NotebookTurnResult:
    holders = get_people_by_relationship(store, relationship)
    existing = get_person_by_name(store, new_name)
    if existing is not None:
        person, code = upsert_person(
            store,
            name=existing.name,
            relationship=relationship,
            source_message_id=source_message_id,
            source_chat_id=chat_id,
        )
        if person is None or code == "failed":
            return _result("I couldn't save that. Nothing was changed.", "correct_person", "failed")
        for holder in holders:
            if holder.id != person.id:
                soft_delete_person(store, holder.id)
        return _result(f"Updated {person.name} as your {relationship}.", "correct_person", "updated")
    if holders:
        person, code = rename_person(store, holders[0].id, new_name)
        if person is None or code != "updated":
            return _result("I couldn't save that. Nothing was changed.", "correct_person", "failed")
        return _result(f"Updated {person.name} as your {relationship}.", "correct_person", "updated")
    return _save_named(
        store,
        chat_id,
        name=new_name,
        relationship=relationship,
        source_message_id=source_message_id,
    )


def _recall_person(store: NotebookBackend, name: str, *, full: bool) -> NotebookTurnResult:
    person = get_person_by_name(store, name)
    logger.info("notebook_turn action=recall_person status=%s", "ok" if person else "missing")
    if person is None:
        return NotebookTurnResult(reply=_NO_PERSON, action="recall_person", status="missing")
    parts: list[str] = []
    if person.relationship:
        parts.append(f"{person.name} is your {person.relationship}.")
    else:
        parts.append(f"I know {person.name}.")
    if person.how_you_know:
        parts.append(f"You know {person.name} from {person.how_you_know}.")
    if person.preferences:
        parts.append(f"{person.name} prefers {person.preferences}.")
    if full and person.phone:
        parts.append(f"Phone: {person.phone}.")
    if full and person.address:
        parts.append(f"Address: {person.address}.")
    return NotebookTurnResult(reply=" ".join(parts), action="recall_person", status="ok")


def _recall_relationship(store: NotebookBackend, word: str) -> NotebookTurnResult:
    rel = _canon_rel(word)
    if rel is None:
        return _result(_NO_PERSON, "recall_person", "missing")
    people = get_people_by_relationship(store, rel)
    logger.info("notebook_turn action=recall_person status=%s", "ok" if people else "missing")
    if not people:
        return NotebookTurnResult(reply=_NO_PERSON, action="recall_person", status="missing")
    if len(people) == 1:
        return NotebookTurnResult(
            reply=f"Your {rel} is {people[0].name}.",
            action="recall_person",
            status="ok",
        )
    names = " and ".join(person.name for person in people)
    return NotebookTurnResult(
        reply=f"Your {rel}s are {names}.",
        action="recall_person",
        status="ok",
    )


def _forget_person(store: NotebookBackend, token: str) -> NotebookTurnResult | None:
    person = get_person_by_name(store, token)
    if person is not None:
        code = soft_delete_person(store, person.id)
        if code == "deleted":
            return _result(f"Forgot {person.name}.", "forget_person", "deleted")
        if code == "missing":
            return _result(f"I don't have {token} saved.", "forget_person", "missing")
        return _result("I couldn't forget that.", "forget_person", "failed")
    rel = _canon_rel(token)
    if rel is None:
        return None
    people = get_people_by_relationship(store, rel)
    if not people:
        return _result(f"I don't have your {rel} saved.", "forget_person", "missing")
    failed = False
    for one in people:
        if soft_delete_person(store, one.id) == "failed":
            failed = True
    if failed:
        return _result("I couldn't forget that.", "forget_person", "failed")
    return _result(f"Forgot your {rel}.", "forget_person", "deleted")


def _handle_recall(
    store: NotebookBackend,
    chat_id: str,
    text: str,
    source_message_id: int | None,
) -> NotebookTurnResult | None:
    decided = _DECIDE.match(text)
    told = _WHEN_TOLD.match(text)
    said = _WHAT_SAID.match(text)
    match = decided or told or said
    if match is None:
        return None
    query = (match.group(1) or "").strip()
    query = re.sub(r"^(?:the|a|an)\s+", "", query, flags=re.IGNORECASE)
    if not query:
        return _result("Tell me what to look for.", "conversation_search", "empty_query")
    hits, code = search_conversations(
        store,
        chat_id=chat_id,
        query=query,
        exclude_message_id=source_message_id,
    )
    if code == "failed":
        return _result(_SEARCH_FAIL, "conversation_search", "failed")
    if code == "empty_query" or not hits:
        return _result(_NOT_FOUND, "conversation_search", "missing")
    return _result(_format_hit(hits[0]), "conversation_search", "found")


def _format_hit(hit: ConversationHit) -> str:
    when = local_date_label(hit.created_at) or "an earlier day"
    flat = " ".join(hit.content.split())
    if len(flat) > 240:
        flat = flat[:237] + "..."
    if hit.kind == "summary" or hit.role == "summary":
        return f'On {when} a summary of this chat said: "{flat}"'
    who = "you" if hit.role == "user" else "I"
    return f'On {when} {who} said: "{flat}"'
