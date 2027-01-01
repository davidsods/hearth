"""HEA-429: one numbered view of what Hearth remembers, with correct and forget by item.

Combines preferences, saved people and notes. Local only. Secrets are never shown.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from hearth_nb.document_memory import PreferenceStore
from hearth_nb.flags import flag_env_value
from hearth_nb.notebook.store import (
    contains_secret,
    list_active_notes,
    list_active_people,
    soft_delete_note,
    soft_delete_person,
    update_note_body,
    upsert_person,
)
from hearth_nb.storage_crypto import StorageCryptoError

if TYPE_CHECKING:
    from hearth_nb.notebook.backend import NotebookBackend

from hearth_nb.web_content_sanitize import _scrub_text  # noqa: PLC2701 - same scrub as stored-note tool output

_PERSON_FIELDS = ("relationship", "how_you_know", "preferences")
_NUMBER = re.compile(r"^\s*#?\s*(\d{1,4})\s*\.?\s*$")
EMPTY_REPLY = "I don't have anything saved about you yet."
MAC_MEMORY_FLAG = "HEARTH_NB_MAC_MEMORY_ENABLED"
NOT_FOUND = "Nothing matched that, so nothing was changed."
_EXPLICIT_FORGET_FLAG = "HEARTH_NB_EXPLICIT_PREFERENCE_FORGET_ENABLED"


@dataclass(frozen=True)
class MemoryItem:
    kind: str  # preference | person | note
    ref: str  # preference key or row ID
    label: str
    value: str
    source: str = ""
    saved_at: str = ""

    def line(self) -> str:
        if contains_secret(f"{self.label} {self.value}"):
            return f"{self.label}: (hidden)"
        text = f"{self.label}: {self.value}" if self.value else self.label
        return f"{text} (from {self.source})" if self.source else text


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


def collect_items(store: NotebookBackend, *, for_mac: bool = False) -> list[MemoryItem]:
    from hearth_nb.memory.knowledge_crawl import SOURCE, source_people

    people = list_active_people(store)
    with store._lock:
        from_contacts = set(source_people(store._conn))
    items = [
        MemoryItem(
            "preference", fact.key, fact.key.replace("_", " "), fact.value,
            {"user": "You", "agent": "Hearth"}.get(fact.source, "") if for_mac else "",
            fact.updated_at if for_mac else "",
        )
        for fact in PreferenceStore(store._conn, store._lock).list_preferences()
    ]
    items += [
        MemoryItem(
            "person", str(p.id), p.name, _person_value(p),
            SOURCE if p.id in from_contacts else ("Saved message" if for_mac and p.source_message_id else ""),
            p.created_at if for_mac else "",
        )
        for p in people
    ]
    items += [
        MemoryItem(
            "note", str(n.id), "note", n.body if for_mac else _one_line(n.body),
            "Saved message" if for_mac and n.source_message_id else "",
            n.created_at if for_mac else "",
        )
        for n in list_active_notes(store)
    ]
    return items


def _mac_memory_row(item: MemoryItem) -> dict[str, str]:
    if item.kind == "preference":
        text = f"Your preference for {item.label} is {item.value}"
    elif item.kind == "person":
        if not item.value:
            text = f"You saved {item.label} as a person"
        elif item.value.startswith("prefers "):
            text = f"{item.label} {item.value}"
        else:
            text = f"{item.label} is {item.value}"
    else:
        text = _one_line(item.value)
    text = " ".join(text.split())
    if not text.endswith((".", "?", "!", "…")):
        text += "."
    try:
        saved_date = datetime.fromisoformat(item.saved_at).date().isoformat()
    except ValueError:
        saved_date = "Unknown"
    return {"kind": item.kind, "ref": item.ref, "text": text,
            "saved_date": saved_date, "source": item.source or "Unknown"}


def run_mac_memory_cli(raw: str) -> dict[str, Any]:
    """Handle one offline JSON list or confirmed delete request from the Mac app."""
    from hearth_nb.flags import is_flag_enabled

    if not is_flag_enabled(MAC_MEMORY_FLAG):
        return {"error": "disabled", "message": "Memory review is off."}

    invalid = {"error": "invalid_request", "message": "Request a memory list or choose one item to delete."}
    try:
        request = json.loads(raw)
    except (ValueError, RecursionError):
        return invalid
    if not isinstance(request, dict):
        return invalid
    listing = request == {"action": "list"}
    kind, ref = request.get("kind"), request.get("ref")
    if not listing:
        if (request.get("action") != "delete" or request.keys() - {"action", "kind", "ref", "confirmed"}
                or kind not in ("preference", "person", "note") or not isinstance(ref, str) or not ref):
            return invalid
        if request.get("confirmed") is not True:
            return {"error": "confirmation_required", "message": "Confirm the deletion to remove this memory."}

    from hearth_nb.memory_learn import _sensitive  # noqa: PLC2701 - share the HEA-736 sensitivity rule
    from hearth_nb.notebook.runtime import notebook_backend_from_env
    from hearth_nb.settings import get_settings

    try:
        store = notebook_backend_from_env(get_settings().data_dir)
        items = collect_items(store, for_mac=True)
        visible = []
        for item in items:
            display_data = " ".join(f"{item.label} {item.value}".split())
            if contains_secret(display_data) or _sensitive(display_data):
                continue
            if item.kind == "preference" and _sensitive(item.ref.replace("_", " ")):
                continue
            visible.append(item)
        if listing:
            message = "" if visible else (
                "Hearth has no memories to show." if items else "Hearth hasn't saved anything yet."
            )
            return {"error": None, "message": message, "items": [_mac_memory_row(item) for item in visible]}
        chosen = next((item for item in visible if item.kind == kind and item.ref == ref), None)
        if chosen is None:
            return {"error": "not_found", "message": NOT_FOUND}
        if forget_item(store, chosen).startswith("Forgot: "):
            return {"error": None, "message": "Hearth deleted this memory."}
        return {"error": "delete_failed", "message": "Hearth couldn't delete this memory. Refresh and try again."}
    except (OSError, RuntimeError, ValueError, sqlite3.Error, StorageCryptoError):
        return {"error": "storage_unavailable", "message": "Hearth couldn't open its saved memory. Try again."}


def format_review(items: list[MemoryItem]) -> str:
    if not items:
        return EMPTY_REPLY
    lines = ["Here's what I remember about you:"]
    lines += [f"{i}. {item.line()}" for i, item in enumerate(items, 1)]
    lines.append('To change one, say "change number 2 to ..." or "forget number 3".')
    return "\n".join(lines)


def resolve(
    items: list[MemoryItem], target: str, *, preference_value_only: bool = False
) -> tuple[MemoryItem | None, str | None]:
    """Pick one item by number or name. Returns (item, None) or (None, reply to show)."""
    text = (target or "").strip()
    if not text:
        return None, "Which item? Say its number from your memory list."
    if not preference_value_only and (m := _NUMBER.match(text)):
        n = int(m.group(1))
        if 1 <= n <= len(items):
            return items[n - 1], None
        return None, f"There is no number {n}; I have {len(items)} saved. Nothing was changed."
    needle = text.casefold()
    if len(needle) < 3:
        return None, NOT_FOUND
    word = re.compile(rf"\b{re.escape(needle)}\b")
    if preference_value_only:
        hits = [
            (i, item)
            for i, item in enumerate(items, 1)
            if item.kind == "preference" and word.search(item.value.casefold())
        ]
    else:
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
        if PreferenceStore(store._conn, store._lock).delete_preference(item.ref):
            return f"Forgot: {item.line()}."
        return NOT_FOUND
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
        if not PreferenceStore(store._conn, store._lock).correct_preference(item.ref, value):
            return NOT_FOUND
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
_FORGET_PREFERENCE = re.compile(
    r"\s*(?:please\s+)?forget\s+that\s+i\s+prefer\s+(.+?)\s*[.!?]?\s*", re.IGNORECASE
)
_YES = re.compile(r"^\s*(yes|y|yeah|yep|sure|ok|okay)\s*[.!]?\s*$", re.IGNORECASE)
_NO = re.compile(r"^\s*(no|n|nope|nah)\s*[.!]?\s*$", re.IGNORECASE)
_RECENT = re.compile(r"\s*(?:please )?what (?:have you learned|did you learn) (?:lately|recently)[?.!]?\s*", re.I)
_PENDING_TTL_S = 600.0
# chat_id -> (expires_at, action, item, new_value, explicit_preference). A restart drops it.
_PENDING: dict[str, tuple[float, str, MemoryItem, str, bool]] = {}


def reset_pending_for_tests() -> None:
    _PENDING.clear()


def try_memory_review(store: NotebookBackend, text: str) -> str | None:
    if _RECENT.fullmatch(text):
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
        try:
            return format_review(collect_items(store))
        except StorageCryptoError as exc:
            return str(exc)
    return None


def handle_memory_turn(store: NotebookBackend, chat_id: str, text: str) -> tuple[str, str] | None:
    """Deterministic memory review/correct/forget. Returns (reply, action) or None to fall through."""
    try:
        return _handle_memory_turn(store, chat_id, text)
    except StorageCryptoError as exc:
        return str(exc), "memory_storage_error"


def _handle_memory_turn(store: NotebookBackend, chat_id: str, text: str) -> tuple[str, str] | None:
    pending = _PENDING.pop(chat_id, None)
    if pending is not None and pending[0] >= time.monotonic():
        _, action, item, new_value, explicit_preference = pending
        if _YES.match(text):
            if explicit_preference and not flag_env_value(_EXPLICIT_FORGET_FLAG):
                return "Forgetting preferences this way is turned off. Nothing was changed.", "memory_forget"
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
    if m := _FORGET_PREFERENCE.fullmatch(text):
        if flag_env_value(_EXPLICIT_FORGET_FLAG):
            return _propose(store, chat_id, "forget", m.group(1), "", explicit_preference=True)
        return None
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
    explicit_preference: bool = False,
) -> tuple[str, str] | None:
    item, reply = resolve(collect_items(store), target, preference_value_only=explicit_preference)
    if item is None:
        if claim_only_if_found and reply == NOT_FOUND:
            return None  # not about saved memory; let the other handlers try
        return str(reply), f"memory_{action}"
    _PENDING[chat_id] = (time.monotonic() + _PENDING_TTL_S, action, item, new_value, explicit_preference)
    if action == "forget":
        return f"Forget this: {item.line()}? Reply yes or no.", "memory_forget"
    value = " ".join(new_value.split())
    return f"Change this: {item.line()}\nTo: {value}? Reply yes or no.", "memory_change"
