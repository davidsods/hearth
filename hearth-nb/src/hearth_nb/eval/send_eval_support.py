"""NB engine hooks for HEA-53 send eval dataset (no hearth_daemon edits)."""

from __future__ import annotations

import os
from typing import Any

from hearth_daemon.eval.models import HearthEvalInputs

from hearth_nb.eval.send_evaluators import reset_send_eval_recording
from hearth_nb.send.backend import recording_backend
from hearth_nb.send.flags import HEARTH_NB_SEND_BACKEND_ENV


def _send_multiturn_allowed(meta: dict, parsed: HearthEvalInputs, label: str) -> bool:
    if meta.get("engine_supported") is not True:
        return False
    if str(meta.get("area") or "") != "send":
        return False
    if label == "pre_turns" and parsed.pre_turns:
        blocked = parsed.seed_messages or parsed.peer_seed_messages or parsed.restart_before_prompt
        return not blocked
    return False


def install_send_eval_nb_gap_patch() -> None:
    import hearth_daemon.eval.nb_engine_support as nb_sup

    orig = nb_sup.nb_engine_gap_reason
    if getattr(orig, "_hearth_nb_send_gap_wrap", False):
        return

    def _wrapped(*, case_inputs: Any, case_metadata: Any, config: Any) -> str | None:
        reason = orig(case_inputs=case_inputs, case_metadata=case_metadata, config=config)
        if reason is None or config.engine != "nb":
            return reason
        if not reason.startswith("multi-turn setup"):
            return reason
        meta = case_metadata if isinstance(case_metadata, dict) else {}
        parsed = HearthEvalInputs.parse(case_inputs)
        for field, label in (
            (parsed.pre_turns, "pre_turns"),
            (parsed.seed_messages, "seed_messages"),
            (parsed.peer_seed_messages, "peer_seed_messages"),
        ):
            if field and _send_multiturn_allowed(meta, parsed, label):
                return None
        return reason

    _wrapped._hearth_nb_send_gap_wrap = True  # type: ignore[attr-defined]
    nb_sup.nb_engine_gap_reason = _wrapped


def apply_send_case_eval_env(meta: dict) -> None:
    """Per-case send eval: recording backend + optional forced failure."""
    reset_send_eval_recording()
    os.environ.setdefault(HEARTH_NB_SEND_BACKEND_ENV, "recording")
    if meta.get("send_backend_fail_next"):
        recording_backend().fail_next = True


def restore_send_case_eval_env() -> None:
    reset_send_eval_recording()