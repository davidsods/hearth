"""Preview-gated file organize — public API (HEA-91 slice B)."""

from __future__ import annotations

from typing import Any

from hearth_nb.file_organize_config import nb_file_organize_enabled, organize_files_enabled
from hearth_nb.file_organize_errors import FileOrganizeValidationError
from hearth_nb.file_organize_exec import (
    execute_bound_plan,
    reset_file_organize_test_hooks,
    set_trash_dir_for_tests,
)
from hearth_nb.file_organize_paths import (
    set_organize_roots_for_tests,
)
from hearth_nb.file_organize_plan import (
    build_bound_plan_payload,
    format_bound_plan_summary,
)

APPLY_FILE_ORGANIZE_PLAN_TOOL_NAME = "apply_file_organize_plan"
BOUND_PLAN_PAYLOAD_KEY = "_hearth_organize_bound"
BOUND_HASH_PAYLOAD_KEY = "_hearth_organize_bound_hash"


def _approval_id_from_kwargs(kwargs: dict[str, Any]) -> str:
    return str(kwargs.get("action_id") or kwargs.get("_hearth_approval_id") or "").strip()


def format_organize_approval_summary(kwargs: dict[str, Any]) -> str:
    bound = kwargs.get(BOUND_PLAN_PAYLOAD_KEY)
    if not bound:
        bound, _ = build_bound_plan_payload(kwargs.get("actions"))
    return format_bound_plan_summary(bound)


def attach_bound_plan_to_payload(kwargs: dict[str, Any]) -> None:
    steps, plan_hash = build_bound_plan_payload(kwargs.get("actions"))
    kwargs[BOUND_PLAN_PAYLOAD_KEY] = steps
    kwargs[BOUND_HASH_PAYLOAD_KEY] = plan_hash


def user_message_requests_file_organize(text: str) -> bool:
    lowered = text.lower()
    clues = (
        "clean up",
        "clean up my",
        "tidy",
        "organize",
        "rename these",
        "move all",
    )
    return any(c in lowered for c in clues)


def execute_file_organize_plan(
    raw_actions: Any | None = None,
    *,
    approval_id: str = "",
    chat_id: str = "",
    source_message_id: str | None = None,
    bound_plan: list[dict[str, Any]] | None = None,
    bound_plan_hash_value: str = "",
    **_: Any,
) -> str:
    from hearth_nb.file_organize_journal import bound_plan_hash

    if not bound_plan or bound_plan_hash(bound_plan) != bound_plan_hash_value:
        return "That confirmation does not match the pending organize plan."
    return execute_bound_plan(
        bound_plan,
        approval_id=approval_id,
        chat_id=chat_id,
    )
