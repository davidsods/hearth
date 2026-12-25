"""HEA-429: one numbered view of what Hearth remembers, with correct and forget by item.

Combines preferences, saved people and notes. Local only. Secrets are never shown.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from hearth_nb.notebook.store import (
    contains_secret,
    list_active_notes,
    list_active_people,
    soft_delete_note,
    soft_delete_person,
    update_note_body,
    upsert_person,
)
if TYPE_CHECKING:
    from hearth_nb.notebook.backend import NotebookBackend

from hearth_nb.web_content_sanitize import _scrub_text  # noqa: PLC2701 - same scrub as stored-note tool output

_PERSON_FIELDS = ("relationship", "how_you_know", "preferences")
_NUMBER = re.compile(r"^\s*#?\s*(\d{1,4})\s*\.?\s*$")
EMPTY_REPLY = "I don't have anything saved about you yet."
NOT_FOUND = "Nothing matched that, so nothing was changed."


@dataclass(frozen=True)
class MemoryItem:
    kind: str  # preference | person | note
    ref: str  # preference key or row ID
    label: str
    value: str
    source: str = ""

    def line(self) -> str:
        if contains_secret(f"{self.label} {self.value}"):
            return f"{self.label}: (hidden)"
        text = f"{self.label}: {self.value}" if self.value else self.label
        return f"{text} (from {self.source})" if self.source else text


def _pref_rows(store: NotebookBackend) -> list[tuple[str, str]]:
    with store._lock:  # noqa: SLF001
        rows = store._conn.execute(  # noqa: SLF001
            "SELECT key, value FROM preferences ORDER BY key ASC"
        ).fetchall()
    return [(str(r[0]), str(r[1])) for r in rows]


def _set_pref(store: NotebookBackend, key: str, value: str) -> None:
    from datetime import datetime, timezone

    with store._lock:  # noqa: SLF001
        store._conn.execute(  # noqa: SLF001
            "UPDATE preferences SET value = ?, source = 'user', updated_at = ? WHERE key = ?",
            (value, datetime.now(timezone.utc).isoformat(), key),
        )
        store._conn.commit()  # noqa: SLF001


def _delete_pref(store: NotebookBackend, key: str) -> bool:
    with store._lock:  # noqa: SLF001
        cur = store._conn.execute("DELETE FROM preferences WHERE key = ?", (key,))  # noqa: SLF001
        store._conn.commit()  # noqa: SLF001
    return cur.rowcount > 0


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


def collect_items(store: NotebookBackend) -> list[MemoryItem]:
    from hearth_nb.memory.knowledge_crawl import SOURCE, source_people

    people = list_active_people(store)
    with store._lock:
        from_contacts = set(source_people(store._conn))
    items = [MemoryItem("preference", k, k.replace("_", " "), v) for k, v in _pref_rows(store)]
    items += [MemoryItem("person", str(p.id), p.name, _person_value(p), SOURCE if p.id in from_contacts else "")
              for p in people]
    items += [MemoryItem("note", str(n.id), "note", _one_line(n.body)) for n in list_active_notes(store)]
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
    if len(needle) < 3:
        return None, NOT_FOUND
    word = re.compile(rf"\b{re.escape(needle)}\b")
    hits = [
        (i, item)
        for i, item in enumerate(items, 1)
        if word.search(item.label.casefold()) or word.search(item.value.casefold())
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


def forget_item(store: NotebookBackend, item: MemoryItem) -> str:
    if item.kind == "preference":
        return f"Forgot: {item.line()}." if _delete_pref(store, item.ref) else NOT_FOUND
    backend = store
    if item.kind == "person":
        code = soft_delete_person(backend, int(item.ref))
    else:
        code = soft_delete_note(backend, int(item.ref))
    return f"Forgot: {item.line()}." if code == "deleted" else "I couldn't forget that. Nothing was changed."


def correct_item(store: NotebookBackend, item: MemoryItem, new_value: str, field: str | None = None) -> str:
    value = " ".join((new_value or "").split())
    if not value:
        return "What should it say instead? Nothing was changed."
    if contains_secret(value):
        return "I can't store passwords or card numbers. Nothing was changed."
    old = item.line()
    if item.kind == "preference":
        _set_pref(store, item.ref, value)
        return f"Updated. Was: {old}. Now: {item.label}: {value}."
    backend = store
    if item.kind == "note":
        note, code = update_note_body(backend, int(item.ref), value)
        if note is None or code in {"empty", "refused", "missing"}:
            return "I couldn't change that note. Nothing was changed."
        return f"Updated. Was: {old}. Now: note: {value}."
    person = next((p for p in list_active_people(backend) if str(p.id) == item.ref), None)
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
    saved, code = upsert_person(backend, name=person.name, target_id=person.id, **{chosen: value})
    if saved is None or code in {"refused", "failed", "empty"}:
        return "I couldn't change that. Nothing was changed."
    return f"Updated. Was: {old}. Now: {saved.name}: {_person_value(saved)}."


_REVIEW = re.compile(
    r"^\s*(?:(?:please|hey)\s+)?(?:what|everything)\b.*\b(?:remember|know|saved|stored|have\s+on\s+me)\b.*\bme\b"
    r"|^\s*(?:show|list)\s+(?:me\s+)?(?:everything|all)\b.*\b(?:remember|saved|know)\b.*$"
    r"|^\s*what(?:'s|\s+is)\s+in\s+(?:your\s+)?memory\s*\??\s*$",
    re.IGNORECASE,
)
_FORGET_NUM = re.compile(r"^\s*(?:please\s+)?forget\s+(?:number|no\.?|item|entry|#)\s*(\d{1,4})\s*\.?\s*$", re.IGNORECASE)
_CHANGE_NUM = re.compile(
    r"^\s*(?:please\s+)?(?:change|update|correct|fix)\s+(?:number|no\.?|item|entry|#)\s*(\d{1,4})\s+to\s+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_CHANGE_NAME = re.compile(
    r"^\s*(?:please\s+)?(?:change|update|correct|fix)\s+(?:my\s+)?(.+?)\s+to\s+(.+?)\s*\.?\s*$", re.IGNORECASE
)
_FORGET_NAME = re.compile(r"^\s*(?:please\s+)?forget\s+(?:my\s+)?(.+?)(?:\s+preference)?\s*\.?\s*$", re.IGNORECASE)
_YES = re.compile(r"^\s*(yes|y|yeah|yep|sure|ok|okay)\s*[.!]?\s*$", re.IGNORECASE)
_NO = re.compile(r"^\s*(no|n|nope|nah)\s*[.!]?\s*$", re.IGNORECASE)
_RECENT = re.compile(r"\s*(?:please )?what (?:have you learned|did you learn) (?:lately|recently)[?.!]?\s*", re.I)
_PENDING_TTL_S = 600.0
# chat_id -> (expires_at, action, item, new_value). In memory only: a restart drops it, which is safe.
_PENDING: dict[str, tuple[float, str, MemoryItem, str]] = {}


def reset_pending_for_tests() -> None:
    _PENDING.clear()


def try_memory_review(store: NotebookBackend, text: str) -> str | None:
    if _RECENT.fullmatch(text):
        from hearth_nb.flags import flag_env_value
        from hearth_nb.memory.knowledge_crawl import FLAG, SOURCE, contacts_memory_access, source_people

        if flag_env_value(FLAG):
            if not contacts_memory_access.get():
                return "I haven't learned anything new recently."
            with store._lock:
                recent = source_people(store._conn, recent=True)
                people = {p.id: p for p in list_active_people(store) if p.id in recent}
            lines = [f"- {p.name} is your {p.relationship} (from {SOURCE})." for person_id in recent
                     if (p := people.get(person_id)) and p.relationship
                     and not contains_secret(f"{p.name} {p.relationship}")]
            return "Here's what I learned recently.\n" + "\n".join(lines) if lines else "I haven't learned anything new recently."
    if _REVIEW.match(text):
        return format_review(collect_items(store))
    return None


def handle_memory_turn(store: NotebookBackend, chat_id: str, text: str) -> tuple[str, str] | None:
    """Deterministic memory review/correct/forget. Returns (reply, action) or None to fall through."""
    pending = _PENDING.pop(chat_id, None)
    if pending is not None and pending[0] >= time.monotonic():
        _, action, item, new_value = pending
        if _YES.match(text):
            current = {(i.kind, i.ref): i for i in collect_items(store)}.get((item.kind, item.ref))
            if current is None:
                return NOT_FOUND, f"memory_{action}"
            reply = forget_item(store, current) if action == "forget" else correct_item(store, current, new_value)
            return reply, f"memory_{action}"
        if _NO.match(text):
            return "OK, nothing was changed.", f"memory_{action}"
    if (review := try_memory_review(store, text)) is not None:
        return review, "memory_review"
    if m := _FORGET_NUM.match(text):
        return _propose(store, chat_id, "forget", m.group(1), "")
    if m := _CHANGE_NUM.match(text):
        return _propose(store, chat_id, "change", m.group(1), m.group(2))
    if m := _CHANGE_NAME.match(text):
        return _propose(store, chat_id, "change", m.group(1), m.group(2), claim_only_if_found=True)
    if m := _FORGET_NAME.match(text):
        return _propose(store, chat_id, "forget", m.group(1), "", claim_only_if_found=True)
    return None


def _propose(
    store: NotebookBackend,
    chat_id: str,
    action: str,
    target: str,
    new_value: str,
    *,
    claim_only_if_found: bool = False,
) -> tuple[str, str] | None:
    item, reply = resolve(collect_items(store), target)
    if item is None:
        if claim_only_if_found and reply == NOT_FOUND:
            return None  # not about saved memory; let the other handlers try
        return str(reply), f"memory_{action}"
    _PENDING[chat_id] = (time.monotonic() + _PENDING_TTL_S, "forget" if action == "forget" else "change", item, new_value)
    if action == "forget":
        return f"Forget this: {item.line()}? Reply yes or no.", "memory_forget"
    value = " ".join(new_value.split())
    return f"Change this: {item.line()}\nTo: {value}? Reply yes or no.", "memory_change"
