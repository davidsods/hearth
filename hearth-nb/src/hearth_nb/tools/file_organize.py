"""Approval-gated file organize tool (HEA-91)."""

from __future__ import annotations

from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.file_organize import (
    APPLY_FILE_ORGANIZE_PLAN_TOOL_NAME,
    BOUND_HASH_PAYLOAD_KEY,
    BOUND_PLAN_PAYLOAD_KEY,
    FileOrganizeValidationError,
    _approval_id_from_kwargs,
    execute_file_organize_plan,
    nb_file_organize_enabled,
)

_OFF = "File organize is disabled (HEARTH_NB_FILE_ORGANIZE_ENABLED=false)."

_ACTION_ITEM = {
    "type": "object",
    "properties": {
        "op": {
            "type": "string",
            "enum": ["move", "rename", "trash"],
            "description": "move, rename, or trash (never permanent delete).",
        },
        "from": {"type": "string", "description": "Source path inside approved folders."},
        "to": {
            "type": "string",
            "description": "Destination path for move/rename (omit for trash).",
        },
    },
    "required": ["op", "from"],
    "additionalProperties": False,
}


class ApplyFileOrganizePlanTool(Tool):
    @property
    def name(self) -> str:
        return APPLY_FILE_ORGANIZE_PLAN_TOOL_NAME

    @property
    def description(self) -> str:
        return (
            "Preview then apply a list of file moves, renames, or trash actions. "
            "Nothing changes until the user confirms."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "actions": {
                    "type": "array",
                    "items": _ACTION_ITEM,
                    "minItems": 1,
                    "maxItems": 50,
                },
            },
            "required": ["actions"],
            "additionalProperties": False,
        }

    async def execute(self, actions: list[Any] | None = None, **kwargs: Any) -> ToolResult:
        if not nb_file_organize_enabled():
            return ToolResult(_OFF)
        try:
            bound = kwargs.get(BOUND_PLAN_PAYLOAD_KEY)
            body = execute_file_organize_plan(
                actions or [],
                approval_id=_approval_id_from_kwargs(kwargs),
                chat_id=str(kwargs.get("_hearth_chat_id") or ""),
                source_message_id=(
                    str(kwargs.get("_hearth_source_message_id"))
                    if kwargs.get("_hearth_source_message_id")
                    else None
                ),
                bound_plan=bound if isinstance(bound, list) else None,
                bound_plan_hash_value=str(kwargs.get(BOUND_HASH_PAYLOAD_KEY) or ""),
            )
        except FileOrganizeValidationError as exc:
            return ToolResult(exc.user_message)
        return ToolResult(body)


def file_organize_tools() -> list[Tool]:
    return [ApplyFileOrganizePlanTool()]
