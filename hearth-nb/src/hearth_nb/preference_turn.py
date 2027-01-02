"""Deterministic remember-preference handling (HEA-173), gated by env flag."""

from __future__ import annotations

import contextvars
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb.action_verify import ToolResultRecord, classify_tool_result
from hearth_nb.context_budget import document_excerpt_char_budget
from hearth_nb.document_memory import HearthDbStore, hearth_db_store
from hearth_nb.documents.sanitize import (
    MAX_PREFERENCE_VALUE_LEN,
    sanitize_document_text,
)
from hearth_nb.flags import flag_env_value, nb_semantic_preference_routing_enabled
from hearth_nb.memory_learn import (
    HEALTH_MEMORY_OFF_NOTICE,
    HEALTH_MEMORY_OPT_IN_FLAG,
    LearnedFact,
    memory_learn_enabled,
    resolve_offer,
    stage_offer,
    telegram_offer_draft,
)
from hearth_nb.preference_reply import (
    finalize_preference_turn_reply,
    format_preference_recall_reply,
    format_preference_saved_reply,
    maybe_extract_preference,
    preference_save_request_clauses,
)
from hearth_nb.reminders.runtime import ReminderTurnContext, get_reminder_turn_context
from hearth_nb.turn_policy import (
    preference_recall_key,
    user_message_preference_incomplete,
    user_message_requests_preference_list,
    user_message_requests_preference_save,
)

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.integrity_hook import TurnIntegrityState
    from hearth_nb.tracing_hook import TracingHook

logger = logging.getLogger(__name__)

_DIET_DISCLOSURE = re.compile(r"i(?:['’]m| am) (vegan|vegetarian|pescatarian)[.!]?", re.IGNORECASE)
_ORDINARY_PREFERENCE_DISCLOSURE = re.compile(
    r"(?:i (?:prefer|like|dislike) [\w'’ -]+"
    r"|my favou?rite [\w -]+ is [\w'’ -]+)[.!]?",
    re.IGNORECASE,
)

HEARTH_NB_PREFERENCE_TURN_ENABLED_ENV = "HEARTH_NB_PREFERENCE_TURN_ENABLED"
_TURN_MEMORY: contextvars.ContextVar[HearthDbStore | None] = contextvars.ContextVar(
    "hearth_nb_turn_hearth_db",
    default=None,
)


def preference_turn_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_PREFERENCE_TURN_ENABLED_ENV)


def _turn_memory() -> HearthDbStore | None:
    return _TURN_MEMORY.get()


def active_preference_memory() -> HearthDbStore | None:
    """Bound hearth.db for this turn (preference save/list tools)."""
    return _TURN_MEMORY.get()


_GENERIC_PREFERENCE_FIELD_LABELS = frozenset(
    {"user", "preference", "preferences", "key", "name", "value", "setting"}
)


def _is_generic_preference_field_label(raw: str) -> bool:
    cleaned = str(raw or "").strip().lower().replace(" ", "_")
    return not cleaned or cleaned in _GENERIC_PREFERENCE_FIELD_LABELS


def _pick_preference_field(
    candidates: list[tuple[str, int]],
    *,
    user_turn_text: str | None,
    in_turn: Any,
) -> str:
    """Prefer a candidate that appears in the user turn, then lower source priority."""
    scored: list[tuple[int, int, str]] = []
    for text, source_prio in candidates:
        appears = 1 if in_turn(text, user_turn_text) else 0
        scored.append((appears, -source_prio, text))
    if not scored:
        return ""
    scored.sort(reverse=True)
    return scored[0][2]


def coerce_preference_tool_args(
    key: str,
    value: str,
    extra: dict[str, Any] | None = None,
    *,
    user_turn_text: str | None = None,
) -> tuple[str, str]:
    """Normalize model/tool kwargs (common alias shapes) to key/value strings."""
    payload = extra or {}
    key_candidates: list[tuple[str, int]] = []
    for raw, source_prio in (
        (key, 2),
        (payload.get("preference_key"), 3),
        (payload.get("name"), 1),
    ):
        text = str(raw or "").strip()
        if text and not _is_generic_preference_field_label(text):
            key_candidates.append((text, source_prio))

    value_candidates: list[tuple[str, int]] = []
    for raw, source_prio in (
        (value, 2),
        (payload.get("preference_value"), 3),
        (payload.get("preference"), 1),
    ):
        text = str(raw or "").strip()
        if text and not _is_generic_preference_field_label(text):
            value_candidates.append((text, source_prio))

    resolved_key = _pick_preference_field(
        key_candidates,
        user_turn_text=user_turn_text,
        in_turn=_preference_key_in_turn,
    )
    resolved_value = _pick_preference_field(
        value_candidates,
        user_turn_text=user_turn_text,
        in_turn=lambda val, ut: _preference_value_in_turn(
            val, user_turn_text=ut, untrusted_document_text=None
        ),
    )
    return resolved_key, resolved_value


def _preference_key_in_turn(key: str, user_turn_text: str | None) -> bool:
    cleaned = key.strip().lower().replace(" ", "_")
    if not cleaned or not (user_turn_text or "").strip():
        return False
    hay = (user_turn_text or "").lower()
    hay_us = hay.replace(" ", "_")
    label = cleaned.replace("_", " ")
    return cleaned in hay_us or label in hay


_PREFERENCE_KEY_FILLER = frozenset(
    {"preferred", "preference", "preferences", "pref", "my", "user", "default", "setting"}
)


def _preference_key_subject_in_turn(key: str, user_turn_text: str) -> str | None:
    """"preferred_units" -> "units" when every non-filler word is one the user typed."""
    words = [w for w in key.split("_") if w and w not in _PREFERENCE_KEY_FILLER]
    typed = set(re.findall(r"[a-z0-9]+", user_turn_text.lower()))
    if not words or not typed.issuperset(words):
        return None
    return "_".join(words)


_DOCUMENT_PREFERENCE_CAPTION = re.compile(
    r"(?:please\s+)?remember\s+"
    r"(?:that\s+)?my\s+([a-z0-9]+(?:[ _]+[a-z0-9]+)*)\s+"
    r"from\s+(?:this\s+(?:attached\s+)?|(?:the\s+)?attached\s+)"
    r"(?:file|document|text file|pdf|attachment)\s*[.!]?",
    re.IGNORECASE,
)
_DOCUMENT_PREFERENCE_VALUES = {"units": {"metric", "imperial"}}
_DOCUMENT_PARTIAL_MARKER = re.compile(
    r"\bshortened to fit\b|\[\s*(?:[^\]\n]*\b)?truncated\b[^\]\n]*\]"
    r"|^\s*(?:parts?|pages?)\s+\d+(?:-\d+)?\s+of\s+\d+\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def _extract_document_preference(user_text: str, excerpt: str) -> tuple[str, str] | None:
    # A full caption match supplies explicit save intent and excludes recall/assertion phrasing.
    caption = _DOCUMENT_PREFERENCE_CAPTION.fullmatch(user_text.strip())
    if caption is None or _DOCUMENT_PARTIAL_MARKER.search(excerpt):
        return None
    key = "_".join(re.split(r"[ _]+", caption[1].lower()))
    allowed_values = _DOCUMENT_PREFERENCE_VALUES.get(key)
    if allowed_values is None:
        return None
    labels = {key, f"preferred_{key}", f"default_{key}"}
    candidates: list[tuple[str, str]] = []
    for line in excerpt.split("\n"):
        label, separator, value = line.strip().partition(":")
        normalized_label = "_".join(label.lower().replace("_", " ").split())
        if separator and normalized_label in labels:
            candidates.append((line.strip(), value.strip().removesuffix(".")))
    if len(candidates) != 1:
        return None
    line, value = candidates[0]
    value = value.lower()
    if value not in allowed_values or sanitize_document_text(line) != line:
        return None
    return key, value


def _preference_value_in_turn(
    value: str,
    *,
    user_turn_text: str | None,
    untrusted_document_text: str | None = None,
) -> bool:
    val = value.strip().lower()
    if not val:
        return False
    parts = [user_turn_text or ""]
    if user_turn_text and user_message_requests_preference_save(user_turn_text):
        if untrusted_document_text:
            parts.append(untrusted_document_text)
    corpus = "\n".join(parts).lower()
    if not corpus.strip():
        return True
    compact = corpus.replace(" ", "").replace("_", "")
    val_compact = val.replace(" ", "").replace("_", "")
    return val in corpus or val_compact in compact


def save_preference_tool_result(
    memory: HearthDbStore,
    *,
    key: str,
    value: str,
    source: str = "agent",
    user_turn_text: str | None = None,
    untrusted_document_text: str | None = None,
) -> str:
    if memory_learn_enabled():
        return "TOOL_ERROR: saving a preference requires confirmation of Hearth's memory offer."
    cleaned_key = key.strip().lower().replace(" ", "_")
    if not cleaned_key:
        return "TOOL_ERROR: preference key must not be empty. Do not claim the preference was saved."
    cleaned_value = (value or "").strip()
    if not cleaned_value:
        return (
            "TOOL_ERROR: preference value must not be empty. "
            "Do not claim the preference was saved."
        )
    if len(cleaned_value) > MAX_PREFERENCE_VALUE_LEN:
        return (
            f"TOOL_ERROR: preference value must be at most {MAX_PREFERENCE_VALUE_LEN} characters. "
            "Do not claim the preference was saved."
        )
    ut = (user_turn_text or "").strip()
    if nb_semantic_preference_routing_enabled() and not preference_save_request_clauses(ut):
        return "TOOL_ERROR: the user must ask to save a preference before it can be stored."
    doc_excerpt = (
        untrusted_document_text
        if ut and user_message_requests_preference_save(ut) and untrusted_document_text
        else None
    )
    if ut:
        if doc_excerpt and not _preference_key_in_turn(cleaned_key, ut):
            subject = _preference_key_subject_in_turn(cleaned_key, ut)
            if subject is None:
                return (
                    "TOOL_ERROR: preference key must match what the user asked to remember. "
                    "Do not claim the preference was saved."
                )
            key = cleaned_key = subject
        if not _preference_value_in_turn(
            cleaned_value,
            user_turn_text=ut,
            untrusted_document_text=doc_excerpt,
        ):
            return (
                "TOOL_ERROR: preference value must appear in the user's message. "
                "Do not claim the preference was saved."
            )
    return _persist_preference(memory, key=key, value=value, source=source)


def _persist_preference(
    memory: HearthDbStore, *, key: str, value: str, source: str
) -> str:
    prior = memory.get_preference(key.strip().lower().replace(" ", "_"))
    try:
        fact = memory.set_preference(key, value, source=source)
    except ValueError as exc:
        return f"TOOL_ERROR: {exc} Do not claim the preference was saved."
    verified = memory.get_preference(fact.key)
    if verified is None or verified.value != fact.value:
        return (
            "TOOL_ERROR: preference was not persisted to the store. "
            "Do not claim the preference was saved."
        )
    from hearth_nb.action_journal import record_preference_save

    ctx = get_reminder_turn_context()
    record_preference_save(
        chat_id=str(ctx.chat_id) if ctx else "hearth-nb",
        key=fact.key,
        prior=prior,
        source_message_id=ctx.source_message_id if ctx else None,
    )
    return f"Saved preference {fact.key}={fact.value}"


def forget_preference_tool_result(memory: HearthDbStore, *, key: str) -> str:
    cleaned_key = key.strip().lower().replace(" ", "_")
    if not cleaned_key:
        return "TOOL_ERROR: preference key must not be empty."
    prior = memory.get_preference(cleaned_key)
    if prior is None:
        return f"No preference stored for {cleaned_key}."
    if not memory.delete_preference(cleaned_key):
        return "TOOL_ERROR: could not forget that preference."
    from hearth_nb.action_journal import record_preference_forget

    ctx = get_reminder_turn_context()
    record_preference_forget(
        chat_id=str(ctx.chat_id) if ctx else "hearth-nb",
        prior=prior,
        source_message_id=ctx.source_message_id if ctx else None,
    )
    return f"Forgot preference {prior.key}."


def list_preferences_tool_result(memory: HearthDbStore) -> str:
    prefs = memory.list_preferences()
    if not prefs:
        return "No preferences stored yet."
    return "\n".join(f"{p.key}: {p.value}" for p in prefs)


def preference_list_model_user_text(user_text: str, memory: HearthDbStore) -> str:
    block = memory.format_preferences_block()
    return (
        "[Hearth already read saved preferences for this message. "
        "Answer in plain text from this list only. If it says none yet, "
        "say that no preferences are saved. Do not invent any.]\n"
        f"Saved preferences:\n{block}\n\n"
        f"User's message: {user_text}"
    )


def try_preference_recall_reply(user_text: str, memory: HearthDbStore) -> str | None:
    recall_key = preference_recall_key(user_text)
    if recall_key is None:
        return None
    fact = memory.get_preference(recall_key)
    if fact is None or not fact.value.strip():
        return None
    logger.info("Recalled stored preference key=%s", fact.key)
    return format_preference_recall_reply(fact.key, fact.value)


class ListPreferencesTool(Tool):
    @property
    def name(self) -> str:
        return "list_preferences"

    @property
    def description(self) -> str:
        return "List all durable preferences currently stored for this user."

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}, "required": []}

    async def execute(self) -> ToolResult:
        mem = _turn_memory()
        if mem is None:
            data_dir = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
            mem = hearth_db_store(data_dir)
        return ToolResult(list_preferences_tool_result(mem))


class SavePreferenceTool(Tool):
    @property
    def name(self) -> str:
        return "save_preference"

    @property
    def description(self) -> str:
        return "Save a durable user preference that should survive restarts."

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "value": {"type": "string"},
                "preference_key": {"type": "string"},
                "preference_value": {"type": "string"},
            },
        }

    async def execute(self, key: str = "", value: str = "", **extra: Any) -> ToolResult:
        ctx = get_reminder_turn_context()
        ut = (ctx.user_turn_text if ctx else "") or ""
        key, value = coerce_preference_tool_args(
            key, value, extra, user_turn_text=ut or None
        )
        mem = _turn_memory()
        if mem is None:
            data_dir = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
            mem = hearth_db_store(data_dir)
        doc_excerpt = ctx.untrusted_document_text if ctx else None
        body = save_preference_tool_result(
            mem,
            key=key,
            value=value,
            source="agent",
            user_turn_text=ut or None,
            untrusted_document_text=doc_excerpt,
        )
        return ToolResult(body)


@dataclass
class PreferenceTurnResult:
    pattern_saved: tuple[str, str] | None = None
    tool_results: list[ToolResultRecord] | None = None
    tools_invoked: list[str] | None = None
    early_reply: str | None = None
    consent_fact: tuple[str, str] | None = None


@dataclass
class PreferenceTurnSetup:
    memory_token: contextvars.Token[HearthDbStore | None] | None = None
    store: HearthDbStore | None = None
    early_reply: str | None = None
    model_user_text: str | None = None
    offer: LearnedFact | None = None


async def _invoke_save_preference(
    registry: ToolRegistry | None,
    *,
    memory: HearthDbStore,
    key: str,
    value: str,
    user_text: str,
    from_document: bool,
) -> tuple[str, ToolResultRecord]:
    if from_document:
        # The document parser already verified intent, key, and value together.
        body = _persist_preference(memory, key=key, value=value, source="user")
    elif registry is not None and registry.get("save_preference") is not None:
        tool = registry.get("save_preference")
        out = await tool.execute(key=key, value=value)  # type: ignore[union-attr]
        body = str(getattr(out, "content", None) or out or "")
        outcome = "success" if body.startswith("Saved preference") else "failed"
        return body, classify_tool_result("save_preference", body, outcome=outcome, source="nanobot")
    else:
        body = save_preference_tool_result(
            memory, key=key, value=value, source="user", user_turn_text=user_text
        )
    outcome = "success" if body.startswith("Saved preference") else "failed"
    return body, classify_tool_result("save_preference", body, outcome=outcome, source="pattern")


async def prepare_preference_turn(
    user_text: str,
    *,
    settings: HearthSettings,
    registry: ToolRegistry | None,
    memory: HearthDbStore,
) -> PreferenceTurnResult | None:
    if not preference_turn_enabled():
        return None
    if user_message_preference_incomplete(user_text):
        return PreferenceTurnResult(tool_results=[], tools_invoked=[])
    extracted = maybe_extract_preference(user_text)
    if memory_learn_enabled():
        return PreferenceTurnResult(consent_fact=extracted) if extracted is not None else None
    from_document = False
    if extracted is None:
        from hearth_nb.turn.handlers.list_read import turn_has_document_or_file_context

        ctx = get_reminder_turn_context()
        # Preparation binds the excerpt and caption together for this turn. The file
        # context flag can also include a stored view, so require an explicit reference
        # to this or the attached file in the matching caption. Attachment age is unavailable.
        if (
            ctx
            and ctx.user_turn_text == user_text
            and ctx.untrusted_document_text
            and turn_has_document_or_file_context()
        ):
            # The binder drops the window label and trims the text. Compare with
            # the original segment so leading whitespace cannot hide a clipped value.
            stored = memory.get_thread_document(ctx.chat_id)
            excerpt_limit = min(
                document_excerpt_char_budget(settings.ollama_num_ctx),
                max(1, settings.document_max_stored_chars),
            )
            if (
                stored is not None
                and len(stored.segments) == 1
                and stored.pages_total <= 1
                and stored.table is None
                and len(stored.segments[0]) < excerpt_limit
                and stored.segments[0].strip() == ctx.untrusted_document_text
            ):
                extracted = _extract_document_preference(
                    user_text, ctx.untrusted_document_text
                )
            from_document = extracted is not None
    if extracted is None:
        return None
    if nb_semantic_preference_routing_enabled() and not from_document:
        # The routed tool handles the request without storing the whole turn as its value.
        return None
    key, value = extracted
    body, record = await _invoke_save_preference(
        registry,
        memory=memory,
        key=key,
        value=value,
        user_text=user_text,
        from_document=from_document,
    )
    if record.status != "ok":
        logger.warning("pattern preference save failed: %s", body)
        return None
    logger.info("Stored preference via pattern key=%s", key)
    return PreferenceTurnResult(
        pattern_saved=(key, value),
        tool_results=[record],
        tools_invoked=["save_preference"],
        early_reply=format_preference_saved_reply(key, value) if from_document or key == "tea_preference" else None,
    )


def complete_memory_offer(
    store: HearthDbStore, decision: tuple[bool, LearnedFact, ReminderTurnContext], *, state: TurnIntegrityState | None = None,
) -> str:
    from hearth_nb.notebook.backend import HearthDbNotebookBackend
    from hearth_nb.notebook.flags import nb_notes_enabled
    from hearth_nb.notebook.turn import save_confirmed_person

    approved, fact, origin = decision
    if not approved:
        return "Okay, I won’t save that."
    if fact.requires_health_opt_in and not flag_env_value(HEALTH_MEMORY_OPT_IN_FLAG):
        return HEALTH_MEMORY_OFF_NOTICE
    if nb_notes_enabled():
        person_reply = save_confirmed_person(
            HearthDbNotebookBackend(store), origin.chat_id, fact.corrected_source or origin.user_turn_text, fact.value,
        )
        if person_reply is not None:
            return person_reply
    if store.get_preference(fact.key) is not None:
        return "That part of your memory is already filled in."
    try:
        body = _persist_preference(store, key=fact.key, value=fact.value, source="user")
    except sqlite3.Error:
        body = ""
    if not body.startswith("Saved preference"):
        return "I couldn’t verify that the memory was saved."
    if state is not None:
        state.pattern_saved = (fact.key, fact.value)
    return format_preference_saved_reply(fact.key, fact.value)


async def apply_preference_turn_before_agent(
    user_text: str,
    *,
    settings: HearthSettings,
    registry: ToolRegistry | None,
    state: TurnIntegrityState,
    tracing_hook: TracingHook,
    channel: str = "hearth-nb",
    reply_target: str | None = None,
    reply_target_message_id: str | None = None,
    allow_offer: bool = True,
    transcript: list[tuple[str, str]] | None = None,
) -> PreferenceTurnSetup:
    store = hearth_db_store(settings.data_dir)
    state.memory = store
    learning = memory_learn_enabled()
    if not learning and not preference_turn_enabled():
        return PreferenceTurnSetup(store=store)
    token = _TURN_MEMORY.set(store)
    setup = PreferenceTurnSetup(memory_token=token, store=store)

    if learning:
        from hearth_nb.memory_review import try_memory_review
        from hearth_nb.notebook.backend import HearthDbNotebookBackend
        from hearth_nb.notebook.flags import nb_notes_enabled

        decision = resolve_offer(
            store, user_text, channel=channel, reply_target=reply_target, transcript=transcript,
            reply_target_message_id=reply_target_message_id,
        )
        if decision is not None:
            setup.early_reply = complete_memory_offer(store, decision, state=state)
            return setup
        if not nb_notes_enabled():
            setup.early_reply = try_memory_review(HearthDbNotebookBackend(store), user_text)
            if setup.early_reply is not None:
                return setup

    pref = await prepare_preference_turn(user_text, settings=settings, registry=registry, memory=store)
    if pref is not None:
        if pref.tool_results:
            state.tool_results.extend(pref.tool_results)
        state.pattern_saved = pref.pattern_saved
        for name in pref.tools_invoked or []:
            content = next((r.content for r in (pref.tool_results or []) if r.name == name), "")
            tracing_hook.record_deterministic_tool(name, result=content)
        if pref.early_reply is not None:
            setup.early_reply = pref.early_reply
            return setup

    recalled = try_preference_recall_reply(user_text, store)
    if recalled is not None:
        setup.early_reply = recalled
        return setup

    if user_message_requests_preference_list(user_text):
        block = list_preferences_tool_result(store)
        tracing_hook.record_deterministic_tool("list_preferences", result=block)
        setup.model_user_text = preference_list_model_user_text(user_text, store)
    elif learning and allow_offer and (pref is None or pref.consent_fact is not None):
        if channel == "hearth-nb":
            fact = await stage_offer(settings, store, user_text, extracted=pref and pref.consent_fact)
            if fact is None:
                return setup
            if fact.requires_health_opt_in:
                if flag_env_value(HEALTH_MEMORY_OPT_IN_FLAG):
                    setup.offer = fact
                else:
                    setup.early_reply = HEALTH_MEMORY_OFF_NOTICE
                return setup

            setup.offer = fact
            auto_turn = (
                get_reminder_turn_context() if flag_env_value("HEARTH_NB_AUTOMATIC_MEMORY_SAVE_ENABLED") else None
            )
            if auto_turn is not None:
                text = user_text.strip()
                if diet := _DIET_DISCLOSURE.fullmatch(text):
                    if fact.value.casefold() != diet[1].lower():
                        return setup
                    # Keep a single diet row even if the learner picks another valid key.
                    fact = LearnedFact("diet", diet[1].lower())
                elif not _ORDINARY_PREFERENCE_DISCLOSURE.fullmatch(text):
                    return setup
                setup.offer = None
                setup.early_reply = _save_ordinary_preference(store, fact, auto_turn, settings.data_dir)
        elif channel == "telegram" and (draft := telegram_offer_draft.get()) is not None:
            if turn := get_reminder_turn_context():
                draft.fact = setup.offer = await stage_offer(settings, store, user_text, telegram_chat_id=turn.chat_id)
    return setup


def _save_ordinary_preference(
    store: HearthDbStore, fact: LearnedFact, turn: ReminderTurnContext, data_dir: Path,
) -> str | None:
    from hearth_nb.action_journal import record_preference_save, undo_enabled

    try:
        saved = store.insert_preference(fact.key, fact.value)
    except sqlite3.Error:
        logger.warning("Could not store an automatically learned preference")
        return "I couldn’t save that to memory."
    if saved is None:
        return None
    if undo_enabled():
        try:
            record_preference_save(
                chat_id=turn.chat_id, key=saved.key, prior=None,
                source_message_id=turn.source_message_id, data_dir=data_dir,
            )
        except sqlite3.Error:
            logger.warning("Could not record undo for an automatically learned preference")
        else:
            return "Saved to memory. Say “Undo that” to remove it."
    return "Saved to memory."


def bind_preference_turn_memory(store: HearthDbStore) -> contextvars.Token[HearthDbStore | None]:
    return _TURN_MEMORY.set(store)


def reset_preference_turn_memory(token: contextvars.Token[HearthDbStore | None] | None) -> None:
    if token is not None:
        _TURN_MEMORY.reset(token)


def finalize_preference_turn_reply_if_enabled(
    user_text: str,
    reply: str,
    *,
    tool_results: Any,
    pattern_saved: tuple[str, str] | None,
) -> str:
    if not preference_turn_enabled():
        return reply
    save_ok = any(
        rec.name == "save_preference" and rec.status == "ok" for rec in tool_results
    )
    return finalize_preference_turn_reply(
        user_text,
        reply,
        pattern_saved=pattern_saved,
        save_preference_succeeded=save_ok,
    )


def preference_tools() -> list[Tool]:
    if not preference_turn_enabled():
        return []
    return [SavePreferenceTool(), ListPreferencesTool()]
