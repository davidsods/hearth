"""HEA-429: one numbered view of what Hearth remembers, with correct and forget by item.

Combines preferences, saved people and notes. Local only. Secrets are never shown.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from hearth_nb.notebook.store import (
    contains_secret,
    get_person_by_name,
    list_active_notes,
    list_active_people,
    soft_delete_note,
    soft_delete_person,
    update_note_body,
    upsert_person,
)
from hearth_nb.web_content_sanitize import _scrub_text  # noqa: PLC2701 - same scrub as stored-note tool output

_PERSON_FIELDS = ("relationship", "how_you_know", "preferences")
_NUMBER = re.compile(r"^\s*#?\s*(\d{1,4})\s*\.?\s*$")
EMPTY_REPLY = "I don't have anything saved about you yet."
NOT_FOUND = "Nothing matched that, so nothing was changed."


@dataclass(frozen=True)
class MemoryItem:
    kind: str  # preference | person | note
    ref: str  # preference key, person name, or note id
    label: str
    value: str

    def line(self) -> str:
        if contains_secret(f"{self.label} {self.value}"):
            return f"{self.label}: (hidden)"
        return f"{self.label}: {self.value}" if self.value else self.label


def _data_dir() -> Path:
    return Path(os.environ["HEARTH_DATA_DIR"]).expanduser()


def _person_value(p) -> str:
    parts = []
    if p.relationship:
        parts.append(f"your {p.relationship}")
    if p.how_you_know:
        parts.append(f"known from {p.how_you_know}")
    if p.preferences:
        parts.append(f"prefers {p.preferences}")
    return ", ".join(parts)


def _one_line(body: str, limit: int = 160) -> str:
    text = " ".join(_scrub_text((body or "").strip()).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def collect_items() -> list[MemoryItem]:
    from hearth_nb.document_memory import hearth_db_store
    from hearth_nb.notebook.runtime import notebook_backend_from_env

    data_dir = _data_dir()
    items = [
        MemoryItem("preference", f.key, f.key.replace("_", " "), f.value)
        for f in hearth_db_store(data_dir).list_preferences()
    ]
    backend = notebook_backend_from_env(data_dir)
    items += [MemoryItem("person", p.name, p.name, _person_value(p)) for p in list_active_people(backend)]
    items += [
        MemoryItem("note", str(n.id), "note", _one_line(n.body))
        for n in list_active_notes(backend)
    ]
    return items


def format_review(items: list[MemoryItem]) -> str:
    if not items:
        return EMPTY_REPLY
    lines = ["Here's what I remember about you:"]
    lines += [f"{i}. {item.line()}" for i, item in enumerate(items, 1)]
    lines.append('To change one, say "change number 2 to ..." or "forget number 3".')
    return "\n".join(lines)


def resolve(items: list[MemoryItem], target: str) -> tuple[MemoryItem | None, str | None]:
    """Pick one item by number or name. Returns (item, None) or (None, reply to show)."""
    text = (target or "").strip()
    if not text:
        return None, "Which item? Say its number from your memory list."
    if m := _NUMBER.match(text):
        n = int(m.group(1))
        if 1 <= n <= len(items):
            return items[n - 1], None
        return None, f"There is no number {n}; I have {len(items)} saved. Nothing was changed."
    needle = text.casefold()
    hits = [
        (i, item)
        for i, item in enumerate(items, 1)
        if needle in item.label.casefold() or needle in item.value.casefold()
    ]
    exact = [h for h in hits if h[1].label.casefold() == needle]
    if len(exact) == 1:
        hits = exact
    if not hits:
        return None, NOT_FOUND
    if len(hits) > 1:
        options = "\n".join(f"{i}. {item.line()}" for i, item in hits[:8])
        return None, f"More than one item matches. Which one do you mean?\n{options}\nNothing was changed."
    return hits[0][1], None


def forget_item(item: MemoryItem) -> str:
    from hearth_nb.document_memory import hearth_db_store
    from hearth_nb.notebook.runtime import notebook_backend_from_env

    if item.kind == "preference":
        ok = hearth_db_store(_data_dir()).delete_preference(item.ref)
        return f"Forgot: {item.line()}." if ok else NOT_FOUND
    backend = notebook_backend_from_env(_data_dir())
    if item.kind == "person":
        person = get_person_by_name(backend, item.ref)
        code = soft_delete_person(backend, person.id) if person else "missing"
    else:
        code = soft_delete_note(backend, int(item.ref))
    return f"Forgot: {item.line()}." if code == "deleted" else "I couldn't forget that. Nothing was changed."


def correct_item(item: MemoryItem, new_value: str, field: str | None = None) -> str:
    from hearth_nb.document_memory import hearth_db_store
    from hearth_nb.notebook.runtime import notebook_backend_from_env

    value = " ".join((new_value or "").split())
    if not value:
        return "What should it say instead? Nothing was changed."
    if contains_secret(value):
        return "I can't store passwords or card numbers. Nothing was changed."
    old = item.line()
    if item.kind == "preference":
        hearth_db_store(_data_dir()).set_preference(item.ref, value)
        return f"Updated. Was: {old}. Now: {item.label}: {value}."
    backend = notebook_backend_from_env(_data_dir())
    if item.kind == "note":
        note, code = update_note_body(backend, int(item.ref), value)
        if note is None or code in {"empty", "refused", "missing"}:
            return "I couldn't change that note. Nothing was changed."
        return f"Updated. Was: {old}. Now: note: {value}."
    person = get_person_by_name(backend, item.ref)
    if person is None:
        return NOT_FOUND
    chosen = (field or "").strip().lower().replace(" ", "_")
    if chosen not in _PERSON_FIELDS:
        filled = [f for f in _PERSON_FIELDS if getattr(person, f)]
        if len(filled) != 1:
            return (
                f"What should I change about {person.name}: their relationship, how you know them, "
                "or what they prefer? Nothing was changed."
            )
        chosen = filled[0]
    saved, code = upsert_person(backend, name=person.name, **{chosen: value})
    if saved is None or code in {"refused", "failed", "empty"}:
        return "I couldn't change that. Nothing was changed."
    return f"Updated. Was: {old}. Now: {saved.name}: {_person_value(saved)}."


def approval_summary(tool_name: str, kwargs: dict) -> str:
    """Plain-language approval text: exactly what will change."""
    try:
        item, reply = resolve(collect_items(), str(kwargs.get("item") or ""))
    except Exception:  # noqa: BLE001 - summary must never break the approval prompt
        return "Change saved memory? yes/no"
    if item is None:
        return str(reply)
    if tool_name == "forget_memory":
        return f"Forget this: {item.line()}? yes/no"
    new = " ".join(str(kwargs.get("new_value") or "").split())
    return f"Change this: {item.line()}\nTo: {new}? yes/no"
