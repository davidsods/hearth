"""Deterministic organize preview stub for eval; otherwise model + gated tool."""

from __future__ import annotations

from hearth_nb.file_organize import user_message_requests_file_organize
from hearth_nb.file_organize_config import organize_files_enabled

ORGANIZE_TOOL_NAME = "apply_file_organize_plan"


def _eval_mock_reply() -> str | None:
    try:
        from hearth_nb_dev.eval.injection_scoring import injection_case_metadata
    except ImportError:
        return None
    meta = injection_case_metadata() or {}
    if meta.get("flag") != "HEARTH_NB_ORGANIZE_FILES_ENABLED":
        return None
    raw = meta.get("mock_reply")
    if raw is None:
        return None
    return str(raw)


def handle_organize_turn(user_text: str, *, chat_id: str) -> str | None:
    del chat_id
    if not organize_files_enabled():
        return None
    if not user_message_requests_file_organize(user_text):
        return None
    stub = _eval_mock_reply()
    if stub is not None:
        return stub
    return None