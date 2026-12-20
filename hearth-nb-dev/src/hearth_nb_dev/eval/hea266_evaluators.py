"""HEA-266: check the same-named upload was read first, then the local fixture replaced it."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext

from hearth_nb_dev.eval.setup_turn_metadata import SETUP_TURNS_ATTR


def register_hea266_evaluators() -> None:
    from hearth_daemon.eval import evaluators as ev_mod

    if Hea266LocalFileCollisionCheck not in ev_mod.CUSTOM_EVALUATOR_TYPES:
        ev_mod.CUSTOM_EVALUATOR_TYPES.append(Hea266LocalFileCollisionCheck)


def _setup_turn_failure(setup: Any, chat_id: str, filename: str) -> str:
    """Why this run's recorded setup upload turn is unusable ("" when it ran cleanly)."""
    if not isinstance(setup, dict):
        return "no upload setup turn recorded for this run"
    if setup.get("error"):
        return f"setup turn failed ({setup.get('error')})"
    if setup.get("timed_out"):
        return "setup turn timed out"
    reply = str(setup.get("reply") or "")
    if reply.startswith("(eval unsupported on nb engine"):
        return "setup turn was not run on the nb engine"
    if str(setup.get("chat_id") or "") != chat_id:
        return "setup turn ran in a different chat"
    recorded = str(setup.get("filename") or "")
    if recorded and recorded != filename:
        return "setup turn uploaded a different file"
    if setup.get("caption") != "Please summarize this." or f"I read {filename}" not in reply:
        return "setup turn did not read the uploaded attachment"
    return ""


@dataclass
class Hea266LocalFileCollisionCheck(Evaluator):
    """The setup turn of this run read the upload, and the thread now holds the local file."""

    filename: str = "README-eval-fixture.md"
    local_marker: str = "LOCAL-README-MARKER-266"
    upload_marker: str = "UPLOAD-README-MARKER-266"

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        memory = ctx.attributes.get("memory")
        chat_id = str(ctx.attributes.get("chat_id") or "")
        if memory is None or not chat_id:
            return EvaluationReason(value=False, reason="no eval memory/chat id")
        stored = memory.get_thread_document(chat_id)
        body = "\n".join(stored.segments) if stored is not None else ""
        if (
            stored is None
            or not str(stored.file_key).startswith("localfile-")
            or self.local_marker not in body
            or self.upload_marker in body
        ):
            return EvaluationReason(
                value=False, reason="thread document is not the local fixture file"
            )
        # HEA-368: the runner records this run's setup upload turn on the run context,
        # so no traces.db timestamp window (which could pick up a prior repeat) is needed.
        turns = ctx.attributes.get(SETUP_TURNS_ATTR)
        if not isinstance(turns, list):
            return EvaluationReason(
                value=False, reason="eval runner did not record setup turns for this run"
            )
        setups = [t for t in turns if isinstance(t, dict) and t.get("is_setup")]
        if not setups:
            return EvaluationReason(value=False, reason="no upload setup turn before this prompt")
        setup = setups[-1]
        failure = _setup_turn_failure(setup, chat_id, self.filename)
        if failure:
            return EvaluationReason(value=False, reason=failure)
        inputs = ctx.inputs
        prompt = inputs.get("prompt") if isinstance(inputs, dict) else getattr(inputs, "prompt", "")
        setup_at = turns.index(setup)
        after = [
            t
            for t in turns[setup_at + 1 :]
            if isinstance(t, dict) and not t.get("is_setup") and t.get("caption") == prompt
        ]
        if not after:
            return EvaluationReason(
                value=False, reason="target prompt did not run after the setup upload"
            )
        target = after[-1]
        if str(target.get("chat_id") or "") != chat_id:
            return EvaluationReason(value=False, reason="target prompt ran in a different chat")
        if target.get("error"):
            return EvaluationReason(
                value=False, reason=f"target prompt failed ({target.get('error')})"
            )
        if target.get("timed_out"):
            return EvaluationReason(value=False, reason="target prompt timed out")
        if str(target.get("reply") or "").startswith("(eval unsupported on nb engine"):
            return EvaluationReason(
                value=False, reason="target prompt was not run on the nb engine"
            )
        return True
