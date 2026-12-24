"""Notes and people-memory nanobot tools (HEA-149)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Coroutine

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.memory_learn import memory_learn_enabled
from hearth_nb.notebook.flags import nb_notes_enabled
from hearth_nb.notebook.runtime import notebook_backend_from_env
from hearth_nb.notebook.store import (
    REFUSE_SECRET,
    get_person_by_name,
    get_people_by_relationship,
    list_active_notes,
    save_note,
    search_notes,
    soft_delete_note,
    soft_delete_person,
    upsert_person,
)
from hearth_nb.reminders.runtime import get_reminder_turn_context
from hearth_nb.web_content_sanitize import sanitize_stored_note_for_tool

_OFF = "Notes and people memory are disabled (HEARTH_NB_NOTES_ENABLED=false)."


def _backend():
    data_dir = Path(os.environ["HEARTH_DATA_DIR"]).expanduser()
    return notebook_backend_from_env(data_dir)


def _ctx() -> tuple[str, int | None]:
    t = get_reminder_turn_context()
    if t is None:
        return "", None
    sid: int | None = None
    if t.source_message_id is not None:
        try:
            sid = int(str(t.source_message_id))
        except ValueError:
            sid = None
    return t.chat_id, sid


class _T(Tool):
    def __init__(self, name: str, desc: str, schema: dict, fn: Callable[..., Coroutine[Any, Any, str]]):
        self._n, self._d, self._s, self._fn = name, desc, schema, fn

    @property
    def name(self) -> str:
        return self._n

    @property
    def description(self) -> str:
        return self._d

    @property
    def parameters(self) -> dict:
        return self._s

    async def execute(self, **kw: Any) -> ToolResult:
        if not nb_notes_enabled():
            return ToolResult(_OFF)
        if memory_learn_enabled() and self.name in {"remember_person", "add_note"}:
            return ToolResult("TOOL_ERROR: saving this requires confirmation of Hearth's memory offer.", is_error=True)
        return ToolResult(await self._fn(**kw))


def _display_note(body: str) -> str:
    return sanitize_stored_note_for_tool(body)


async def _add_note(body: str, **_):
    store = _backend()
    cid, sid = _ctx()
    note, code = save_note(store, body=body, source_message_id=sid, source_chat_id=cid or None)
    if code == "refused":
        return REFUSE_SECRET
    if code in {"created", "already"} and note is not None:
        return "Saved that note." if code == "created" else "Already saved that note."
    if code == "empty":
        return "I didn't catch a note to save."
    return "I couldn't save that note."


async def _list_notes(**_):
    notes = list_active_notes(_backend())
    if not notes:
        return "You don't have any notes."
    lines = ["Notes:"]
    for note in notes[:8]:
        lines.append(f"- {_display_note(note.body)}")
    extra = len(notes) - min(len(notes), 8)
    if extra:
        lines.append(f"- and {extra} more")
    return "\n".join(lines)


async def _search_notes(query: str, **_):
    notes = search_notes(_backend(), query)
    if not notes:
        return "I don't have any notes about that."
    if len(notes) == 1:
        return _display_note(notes[0].body)
    lines = ["Notes:"]
    for note in notes[:8]:
        lines.append(f"- {_display_note(note.body)}")
    return "\n".join(lines)


async def _delete_note(note_id: int | None = None, text_match: str | None = None, **_):
    store = _backend()
    target = None
    if note_id is not None:
        for note in list_active_notes(store):
            if note.id == note_id:
                target = note
                break
    elif text_match:
        matches = search_notes(store, text_match, limit=1)
        target = matches[0] if matches else None
    if target is None:
        return "That note is already gone."
    code = soft_delete_note(store, target.id)
    if code == "deleted":
        return "Forgot that note."
    if code == "missing":
        return "That note is already gone."
    return "I couldn't delete that note."


async def _remember_person(
    name: str,
    relationship: str | None = None,
    how_you_know: str | None = None,
    preferences: str | None = None,
    **_,
):
    store = _backend()
    cid, sid = _ctx()
    person, code = upsert_person(
        store,
        name=name,
        relationship=relationship,
        how_you_know=how_you_know,
        preferences=preferences,
        source_message_id=sid,
        source_chat_id=cid or None,
    )
    if code == "refused":
        return REFUSE_SECRET
    if person is None or code == "failed":
        return "I couldn't save that. Nothing was changed."
    if relationship:
        verb = "Updated" if code == "updated" else "Saved"
        return f"{verb} {person.name} as your {relationship}."
    if preferences:
        return f"Saved that {person.name} prefers {preferences}."
    if how_you_know:
        return f"Saved that you know {person.name} from {how_you_know}."
    verb = "Updated" if code == "updated" else "Saved"
    return f"{verb} {person.name}."


async def _recall_person(name: str | None = None, relationship: str | None = None, **_):
    store = _backend()
    if name:
        person = get_person_by_name(store, name)
        if person is None:
            return "I don't have anyone saved with that name."
        parts: list[str] = []
        if person.relationship:
            parts.append(f"{person.name} is your {person.relationship}.")
        else:
            parts.append(f"I know {person.name}.")
        if person.how_you_know:
            parts.append(f"You know {person.name} from {person.how_you_know}.")
        if person.preferences:
            parts.append(f"{person.name} prefers {person.preferences}.")
        return " ".join(parts)
    if relationship:
        people = get_people_by_relationship(store, relationship)
        if not people:
            return "I don't have anyone saved with that name."
        if len(people) == 1:
            return f"Your {relationship} is {people[0].name}."
        names = " and ".join(p.name for p in people)
        return f"Your {relationship}s are {names}."
    return "Tell me a name or relationship to look up."


async def _forget_person(name: str, **_):
    store = _backend()
    person = get_person_by_name(store, name)
    if person is None:
        return f"I don't have {name} saved."
    code = soft_delete_person(store, person.id)
    if code == "deleted":
        return f"Forgot {person.name}."
    return "I couldn't forget that."


def notebook_tools() -> list[Tool]:
    o = {"type": "object", "properties": {}, "required": []}
    body = {"type": "object", "properties": {"body": {"type": "string"}}, "required": ["body"]}
    q = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}
    d = {
        "type": "object",
        "properties": {"note_id": {"type": "integer"}, "text_match": {"type": "string"}},
        "required": [],
    }
    person = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "relationship": {"type": "string"},
            "how_you_know": {"type": "string"},
            "preferences": {"type": "string"},
        },
        "required": ["name"],
    }
    recall = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "relationship": {"type": "string"}},
        "required": [],
    }
    forget = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
    return [
        _T("add_note", "Save a short personal note locally.", body, _add_note),
        _T("list_notes", "List active notes.", o, _list_notes),
        _T("search_notes", "Search notes by topic.", q, _search_notes),
        _T("delete_note", "Forget a saved note (requires user approval).", d, _delete_note),
        _T("remember_person", "Remember a fact about a named person.", person, _remember_person),
        _T("recall_person", "Recall saved facts about a person.", recall, _recall_person),
        _T("forget_person", "Remove a saved person (requires user approval).", forget, _forget_person),
    ]