"""HEA-266: check the same-named upload was read first, then the local fixture replaced it."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext


def register_hea266_evaluators() -> None:
    from hearth_daemon.eval import evaluators as ev_mod

    if Hea266LocalFileCollisionCheck not in ev_mod.CUSTOM_EVALUATOR_TYPES:
        ev_mod.CUSTOM_EVALUATOR_TYPES.append(Hea266LocalFileCollisionCheck)


def _turns(memory_path: Path, case_name: str) -> list[tuple[str, str, str, float]]:
    """(chat_ref, user_message, final_reply, ended_at) for this case, oldest first."""
    best: list[tuple[float, str, str, str]] = []
    for traces in sorted(Path(memory_path).parent.glob("**/traces.db")):
        try:
            with sqlite3.connect(f"file:{traces}?mode=ro", uri=True) as conn:
                found = conn.execute(
                    "SELECT started_at, chat_ref, user_message, final_reply, ended_at FROM turns"
                    " WHERE label = ?",
                    (case_name,),
                ).fetchall()
        except sqlite3.Error:
            continue
        if len(found) > len(best):
            best = [
                (float(t or 0), str(c), str(u or ""), str(r or ""), float(e or t or 0))
                for t, c, u, r, e in found
            ]
    best.sort(key=lambda row: row[0])
    return [(c, u, r, e) for _t, c, u, r, e in best]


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
        inputs = ctx.inputs
        prompt = inputs.get("prompt") if isinstance(inputs, dict) else getattr(inputs, "prompt", "")
        turns = _turns(Path(memory.path), str(ctx.name))
        # Only this run: the latest turn with this prompt, and the turn just before it in
        # the same chat, which must be the upload setup turn.
        last = max((i for i, (_c, u, _r, _e) in enumerate(turns) if u == prompt), default=None)
        # The prompt turn must belong to this run: it ended within this run's duration.
        if last is not None and time.time() - turns[last][3] > float(ctx.duration) + 5.0:
            return EvaluationReason(value=False, reason="prompt turn trace is not from this run")
        if last is None or last == 0:
            return EvaluationReason(value=False, reason="no upload setup turn before this prompt")
        chat, message, reply, _ended = turns[last - 1]
        if (
            chat != turns[last][0]
            or message != "Please summarize this."
            or f"I read {self.filename}" not in reply
        ):
            return EvaluationReason(
                value=False, reason="setup turn did not read the uploaded attachment"
            )
        return True
