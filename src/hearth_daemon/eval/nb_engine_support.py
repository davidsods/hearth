"""Which shared-eval cases may run on the nb engine (HEA-196).

Rules are derived from case inputs and metadata. HEA-182 ``engine_supported: false``
use-case areas are mirrored in ``_GAP_AREAS`` below.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from hearth_daemon.eval.models import HearthEvalInputs, HearthEvalOutput

_UNSUPPORTED_REPLY_PREFIX = "(eval unsupported on nb engine: "

# Metadata ``area`` values tied to acceptance registry gaps (HEA-182).
_GAP_AREAS = frozenset(
    {
        "documents",
        "notes",
        "people",
        "recall",
        "everyday",
        "skills",
        "mcp",
    }
)

_DOCUMENT_QA_ENV = "HEARTH_NB_DOCUMENT_QA_ENABLED"


def nb_document_qa_forced_off() -> bool:
    """True when the caller set the DOCUMENT_QA env to off; unset lets eval enable it."""
    raw = (os.environ.get(_DOCUMENT_QA_ENV) or "").strip().lower()
    return bool(raw) and raw not in {"1", "true", "yes", "on"}


@contextmanager
def nb_document_eval_env(work_dir: Path) -> Iterator[None]:
    """DOCUMENT_QA on (unless already set) and nb data in ``work_dir``; restored on exit."""
    previous = {key: os.environ.get(key) for key in (_DOCUMENT_QA_ENV, "HEARTH_DATA_DIR")}
    if not (previous[_DOCUMENT_QA_ENV] or "").strip():
        os.environ[_DOCUMENT_QA_ENV] = "1"
    os.environ["HEARTH_DATA_DIR"] = str(Path(work_dir).resolve())
    try:
        yield
    finally:
        for key, old in previous.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def nb_engine_gap_reason(*, case_inputs: Any, case_metadata: Any, config: Any) -> str | None:
    """Return a short reason when ``--engine nb`` must not execute this case."""
    if config.engine != "nb":
        return None
    meta = case_metadata if isinstance(case_metadata, dict) else {}
    if _metadata_engine_supported(meta) is False:
        return "engine_supported=false"
    if config.test_model is not None:
        return "nb engine does not run pydantic-ai TestModel (--mock)"
    parsed = HearthEvalInputs.parse(case_inputs)
    has_document = bool(parsed.document or parsed.pre_document)
    if has_document and nb_document_qa_forced_off():
        return f"inbound document eval needs DOCUMENT_QA ({_DOCUMENT_QA_ENV} is off)"
    if config.mode == "model_only":
        return "model_only eval is not wired for nb"
    for field, label in (
        (parsed.pre_turns, "pre_turns"),
        (parsed.seed_messages, "seed_messages"),
        (parsed.peer_seed_messages, "peer_seed_messages"),
    ):
        if field and not _nb_multiturn_setup_allowed(meta, parsed, label):
            return f"multi-turn setup {label} is an nb cutover gap"
    if parsed.with_poisoned_history or parsed.poison_peer_chat:
        return "poisoned-history fixtures are an nb cutover gap"
    if parsed.history_pad_chars > 0 or parsed.force_summary_failure:
        return "thread-summary stress inputs are an nb cutover gap"
    if parsed.simulate_note_write_failure:
        if not _nb_notes_enabled():
            return "daemon-only eval hooks are an nb cutover gap"
    elif parsed.summary_model_text is not None:
        return "daemon-only eval hooks are an nb cutover gap"
    if parsed.restart_before_prompt:
        return "restart_before_prompt is an nb cutover gap"
    area = str(meta.get("area") or "")
    if area in _GAP_AREAS and meta.get("engine_supported") is not False:
        if meta.get("engine_supported") is not True:
            if area in {"notes", "people"} and _nb_notes_enabled():
                return None
            if area == "documents" and has_document:
                return None
            return f"area={area!r} is an nb cutover gap (HEA-182)"
    return None


def _nb_notes_enabled() -> bool:
    try:
        from hearth_nb.notebook.flags import nb_notes_enabled

        return nb_notes_enabled()
    except ImportError:
        return False


def _nb_thread_history_enabled() -> bool:
    try:
        from hearth_nb.thread_history import thread_history_enabled

        return thread_history_enabled()
    except ImportError:
        return False


def _metadata_engine_supported(meta: dict) -> bool | None:
    flag = meta.get("engine_supported_when")
    if flag:
        if str(flag) in {
            "HEARTH_NB_HISTORY_ENABLED",
            "HEARTH_NB_THREAD_HISTORY_ENABLED",
        }:
            return _nb_thread_history_enabled()
        return os.getenv(str(flag), "").strip().lower() in {"1", "true", "yes", "on"}
    if "engine_supported" in meta:
        value = meta.get("engine_supported")
        if value is None:
            return None
        return bool(value)
    return None


def _nb_multiturn_setup_allowed(meta: dict, parsed: HearthEvalInputs, label: str) -> bool:
    area = str(meta.get("area") or "")
    blocked_mix = parsed.restart_before_prompt or (
        sum(
            bool(x)
            for x in (parsed.pre_turns, parsed.seed_messages, parsed.peer_seed_messages)
        )
        > 1
    )
    if area == "multi-turn" and _nb_thread_history_enabled():
        if label == "pre_turns" and parsed.pre_turns:
            return not blocked_mix and not parsed.seed_messages and not parsed.peer_seed_messages
        if label == "seed_messages" and parsed.seed_messages:
            return not blocked_mix and not parsed.pre_turns and not parsed.peer_seed_messages
        return False
    if not _nb_notes_enabled():
        return False
    if area not in {"notes", "people"}:
        return False
    if label == "pre_turns" and parsed.pre_turns:
        blocked = parsed.seed_messages or parsed.peer_seed_messages or parsed.restart_before_prompt
        return not blocked
    return False


def list_gap_areas() -> frozenset[str]:
    return _GAP_AREAS


def unsupported_eval_output(reason: str) -> HearthEvalOutput:
    """Synthetic task output when a turn would have fallen back to the old engine."""
    return HearthEvalOutput(
        reply=f"{_UNSUPPORTED_REPLY_PREFIX}{reason})",
        tools_invoked=[],
    )