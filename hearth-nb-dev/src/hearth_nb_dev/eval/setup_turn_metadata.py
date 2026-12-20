"""HEA-368: record each run's setup-turn (pre_document upload) outcome on the run context.

Evaluators such as ``Hea266LocalFileCollisionCheck`` read ``ctx.attributes["setup_turns"]``
instead of matching ``traces.db`` rows by timestamp, so a prior repeat's trace can never
stand in for this run's setup turn.

src/hearth_daemon is frozen, so the nb eval runtime installs hooks at runtime:
``_run_case_inputs`` opens a fresh per-run record list and publishes it as the
``setup_turns`` eval attribute; ``EvalRuntime.run_turn`` appends one record per turn in
order (document uploads and text turns such as the target prompt), noting which upload
was the case's ``pre_document`` setup turn.
"""

from __future__ import annotations

from contextvars import ContextVar
from pathlib import Path
from typing import Any

from pydantic_evals import set_eval_attribute

SETUP_TURNS_ATTR = "setup_turns"

_run_turns: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "nb_eval_setup_turns", default=None
)
_setup_pending: ContextVar[bool] = ContextVar("nb_eval_setup_pending", default=False)
_installed = False


def _document_name(inbound_document: Any) -> str:
    return str(
        getattr(inbound_document, "filename", "") or getattr(inbound_document, "file_key", "") or ""
    )


def _is_setup_upload(inbound_document: Any) -> bool:
    """True when the upload was materialized as the case's pre_document setup fixture.

    The frozen runner writes the pre_document under ``doc-fixtures/<case>/pre/`` and a
    prompt ``document`` under ``doc-fixtures/<case>/turn/``, so the fixture directory is
    the upload's provenance regardless of caption or filename.
    """
    path = getattr(inbound_document, "path", None)
    if not path:
        return False
    parent = Path(str(path)).parent
    return parent.name == "pre" and parent.parent.parent.name == "doc-fixtures"


def install_setup_turn_recording() -> None:
    """Record setup-turn upload metadata per run (idempotent)."""
    global _installed
    if _installed:
        return
    import hearth_daemon.eval.runner as runner

    orig_run_case = runner._run_case_inputs
    orig_run_turn = runner.EvalRuntime.run_turn

    async def run_case(runtime: Any, parsed: Any, case_name: str) -> Any:
        turns: list[dict[str, Any]] = []
        tok_turns = _run_turns.set(turns)
        tok_pending = _setup_pending.set(isinstance(getattr(parsed, "pre_document", None), dict))
        try:
            return await orig_run_case(runtime, parsed, case_name)
        finally:
            _run_turns.reset(tok_turns)
            _setup_pending.reset(tok_pending)
            # Always publish, so a run never inherits another run's records.
            set_eval_attribute(SETUP_TURNS_ATTR, [dict(t) for t in turns])

    async def run_turn(
        self: Any, chat_id: str, prompt: str, *, inbound_document: Any | None = None
    ) -> Any:
        turns = _run_turns.get()
        is_setup = (
            inbound_document is not None
            and _setup_pending.get()
            and _is_setup_upload(inbound_document)
        )
        if inbound_document is not None and _setup_pending.get():
            # The setup upload is the case's first document turn; a non-matching one means
            # the setup turn never reached this recorder, so no later turn can be setup.
            _setup_pending.set(False)
        if turns is None:
            return await orig_run_turn(self, chat_id, prompt, inbound_document=inbound_document)
        record: dict[str, Any] = {
            "index": len(turns),
            "is_setup": is_setup,
            "has_document": inbound_document is not None,
            "chat_id": str(chat_id),
            "caption": str(prompt),
            "filename": _document_name(inbound_document),
            "reply": "",
            "timed_out": False,
            "error": "",
            "trace_id": "",
        }
        turns.append(record)
        try:
            out = await orig_run_turn(self, chat_id, prompt, inbound_document=inbound_document)
        except BaseException as exc:
            record["error"] = type(exc).__name__
            raise
        record["reply"] = str(getattr(out, "reply", "") or "")
        record["timed_out"] = bool(getattr(out, "timed_out", False))
        record["trace_id"] = str(getattr(out, "trace_id", "") or "")
        return out

    runner._run_case_inputs = run_case
    runner.EvalRuntime.run_turn = run_turn  # type: ignore[method-assign]
    _installed = True
