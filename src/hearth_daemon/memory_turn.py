"""Deterministic memory turn handling (before the agent)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from hearth_daemon.memory_extract import extract_correction, extract_memory_candidate
from hearth_daemon.memory_policy import (
    is_affirmation,
    is_denial,
    memory_needs_confirmation,
    must_refuse_memory_save,
)
from hearth_daemon.memory import MemoryStore, ThreadMessage
from hearth_daemon.turn_policy import (
    user_message_preference_incomplete,
    user_message_requests_preference_save,
)
from hearth_daemon.user_memory_store import (
    clear_pending_forget_all,
    clear_pending_memory_confirmation,
    forget_all_user_memories,
    forget_user_memory,
    get_pending_forget_all,
    get_pending_memory_confirmation,
    get_user_memory_auto_save,
    save_pending_forget_all,
    save_pending_memory_confirmation,
    save_user_memory,
    set_user_memory_auto_save,
)

_WHAT_REMEMBER = re.compile(
    r"^\s*what do you remember(?:\s+about me)?\s*\??\s*$",
    re.IGNORECASE,
)
_FORGET_THAT = re.compile(r"^\s*forget\s+that\s*\.?\s*$", re.IGNORECASE)
_FORGET_ALL = re.compile(r"^\s*forget\s+everything\s*\.?\s*$", re.IGNORECASE)
_FORGET_MY = re.compile(
    r"^\s*forget\s+my\s+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_TURN_OFF_AUTO = re.compile(
    r"^\s*turn\s+off\s+auto[- ]?save\s*\.?\s*$",
    re.IGNORECASE,
)
_TURN_ON_AUTO = re.compile(
    r"^\s*turn\s+on\s+auto[- ]?save\s*\.?\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MemoryTurnResult:
    reply: str
    memory_saved: tuple[str, str] | None = None
    skip_agent: bool = True
    append_to_model_reply: bool = False


def try_handle_memory_turn(
    store: MemoryStore,
    *,
    chat_id: str,
    user_text: str,
    last_user_message: ThreadMessage | None,
    preference_saved_this_turn: bool = False,
) -> MemoryTurnResult | None:
    text = user_text.strip()
    if not text:
        return None

    if get_pending_forget_all(store, chat_id):
        if is_affirmation(text):
            n = forget_all_user_memories(store)
            clear_pending_forget_all(store, chat_id)
            return MemoryTurnResult(
                reply=f"Forgot everything ({n} memories removed).",
                skip_agent=True,
            )
        if is_denial(text):
            clear_pending_forget_all(store, chat_id)
            return MemoryTurnResult(reply="OK — I kept your memories.", skip_agent=True)
        return MemoryTurnResult(
            reply='Reply yes to delete all memories, or no to keep them.',
            skip_agent=True,
        )

    pending = get_pending_memory_confirmation(store, chat_id)
    if pending is not None:
        key, value, topic, _src_id, _reason = pending
        if is_affirmation(text):
            clear_pending_memory_confirmation(store, chat_id)
            mem, err = save_user_memory(
                store,
                memory_key=key,
                value=value,
                topic=topic,
                user_turn_text=None,
                source_message_id=last_user_message.id if last_user_message else None,
                source_chat_id=chat_id,
                source_created_at=last_user_message.created_at if last_user_message else None,
            )
            if err or mem is None:
                return MemoryTurnResult(reply=err or "Could not save that.", skip_agent=True)
            return MemoryTurnResult(
                reply=format_saved_line(key, value),
                memory_saved=(key, value),
                skip_agent=True,
            )
        if is_denial(text):
            clear_pending_memory_confirmation(store, chat_id)
            return MemoryTurnResult(reply="OK — I won't save that.", skip_agent=True)
        return MemoryTurnResult(
            reply=f"Should I remember {value!r}? Reply yes or no.",
            skip_agent=True,
        )

    if _WHAT_REMEMBER.match(text):
        return MemoryTurnResult(reply=store.format_memories_for_user(), skip_agent=True)

    if _FORGET_ALL.match(text):
        save_pending_forget_all(store, chat_id)
        return MemoryTurnResult(
            reply="That removes every memory. Reply yes to confirm, or no to cancel.",
            skip_agent=True,
        )

    if _FORGET_THAT.match(text):
        # Drop the most recently updated active memory
        active = store.list_active_user_memories()
        if not active:
            return MemoryTurnResult(reply="Nothing to forget yet.", skip_agent=True)
        latest = max(active, key=lambda m: m.updated_at)
        _n, msg = forget_user_memory(store, query=latest.memory_key)
        return MemoryTurnResult(reply=msg, skip_agent=True)

    m = _FORGET_MY.match(text)
    if m:
        _n, msg = forget_user_memory(store, query=m.group(1))
        return MemoryTurnResult(reply=msg, skip_agent=True)

    if _TURN_OFF_AUTO.match(text):
        set_user_memory_auto_save(store, False)
        return MemoryTurnResult(reply="Auto-save is off.", skip_agent=True)
    if _TURN_ON_AUTO.match(text):
        set_user_memory_auto_save(store, True)
        return MemoryTurnResult(reply="Auto-save is on.", skip_agent=True)

    refuse = must_refuse_memory_save(text)
    if refuse:
        return MemoryTurnResult(reply=refuse, skip_agent=True)

    correction = extract_correction(text)
    if correction is not None:
        mem, err = save_user_memory(
            store,
            memory_key=correction.memory_key,
            value=correction.value,
            topic=correction.topic,
            user_turn_text=text,
            source_message_id=last_user_message.id if last_user_message else None,
            source_chat_id=chat_id,
            source_created_at=last_user_message.created_at if last_user_message else None,
        )
        if err or mem is None:
            return MemoryTurnResult(reply=err or "Could not update that.", skip_agent=True)
        return MemoryTurnResult(
            reply=f"Updated: {correction.display} (replaced the older fact).",
            memory_saved=(correction.memory_key, correction.value),
            skip_agent=True,
        )

    if preference_saved_this_turn:
        return None

    if user_message_preference_incomplete(text):
        return None

    if not get_user_memory_auto_save(store):
        return None

    explicit = user_message_requests_preference_save(text)
    extracted = extract_memory_candidate(text)
    if extracted is None:
        return None

    reason = memory_needs_confirmation(text, explicit_remember=explicit)
    if reason is not None and not explicit:
        save_pending_memory_confirmation(
            store,
            chat_id=chat_id,
            memory_key=extracted.memory_key,
            value=extracted.value,
            topic=extracted.topic,
            source_message_id=last_user_message.id if last_user_message else None,
            reason=reason,
        )
        label = "a health/money detail" if reason == "sensitive" else "that"
        return MemoryTurnResult(
            reply=f"Should I remember {label} ({extracted.display})? Reply yes or no.",
            skip_agent=True,
        )

    mem, err = save_user_memory(
        store,
        memory_key=extracted.memory_key,
        value=extracted.value,
        topic=extracted.topic,
        user_turn_text=text,
        source_message_id=last_user_message.id if last_user_message else None,
        source_chat_id=chat_id,
        source_created_at=last_user_message.created_at if last_user_message else None,
    )
    if err or mem is None:
        if explicit:
            return MemoryTurnResult(reply=err or "Could not save that.", skip_agent=True)
        return None
    standalone = len(text.split()) <= 10
    if standalone:
        return MemoryTurnResult(
            reply=format_saved_line(extracted.memory_key, extracted.value),
            memory_saved=(extracted.memory_key, extracted.value),
            skip_agent=True,
        )
    return MemoryTurnResult(
        reply="",
        memory_saved=(extracted.memory_key, extracted.value),
        skip_agent=False,
        append_to_model_reply=True,
    )


def format_saved_line(memory_key: str, value: str) -> str:
    if memory_key in {"diet", "trait"}:
        return f"Got it, saved that you're {value}."
    if memory_key == "allergy":
        return f"Got it, saved that you're {value}."
    label = memory_key.replace("_", " ")
    return f"Got it, saved that {label} is {value}."