"""In-process scripted Ollama turns for nb full-agent eval (HEA-179).

``nb_recorded_reply`` rows replay ``mock_reply`` (and optional ``mock_call_tools``)
through the real agent loop and ``HearthIntegrityHook`` when eval runs against
loopback Ollama without the hermetic ``/hermetic/recorded-reply`` endpoint.
"""

from __future__ import annotations

import contextvars
import json
import os
import uuid
from dataclasses import dataclass, field
from typing import Any

from nanobot.providers.base import LLMResponse, ToolCallRequest

_SCRIPT: contextvars.ContextVar[list["EvalRecordedStep"] | None] = contextvars.ContextVar(
    "hearth_nb_eval_recorded_script", default=None
)


@dataclass(frozen=True)
class EvalRecordedStep:
    """One provider response in order: tool call(s) and/or assistant text."""

    content: str | None = None
    tool_name: str | None = None
    tool_arguments: dict[str, Any] = field(default_factory=dict)


def egress_eval_mode() -> bool:
    return (os.environ.get("HEARTH_EGRESS_EVAL_MODE") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def arm_eval_script(steps: list[EvalRecordedStep]) -> contextvars.Token[list[EvalRecordedStep] | None]:
    return _SCRIPT.set(list(steps))


def reset_eval_script(token: contextvars.Token[list[EvalRecordedStep] | None]) -> None:
    _SCRIPT.reset(token)


def clear_eval_script() -> None:
    _SCRIPT.set(None)


def eval_script_armed() -> bool:
    return bool(_SCRIPT.get())


def steps_from_eval_metadata(
    *,
    mock_reply: str | None,
    mock_call_tools: list[str] | None,
) -> list[EvalRecordedStep]:
    if mock_reply is None or not str(mock_reply).strip():
        return []
    steps: list[EvalRecordedStep] = []
    for name in mock_call_tools or []:
        tool = str(name).strip()
        if tool:
            steps.append(EvalRecordedStep(tool_name=tool, tool_arguments={}))
    steps.append(EvalRecordedStep(content=str(mock_reply)))
    return steps


def next_eval_llm_response() -> LLMResponse | None:
    if not egress_eval_mode():
        return None
    script = _SCRIPT.get()
    if not script:
        return None
    step = script.pop(0)
    if not script:
        _SCRIPT.set(None)
    if step.tool_name:
        args = step.tool_arguments or {}
        arguments = args if isinstance(args, str) else json.dumps(args)
        call = ToolCallRequest(
            id=f"eval-{uuid.uuid4().hex[:12]}",
            name=step.tool_name,
            arguments=arguments,
        )
        return LLMResponse(
            content=step.content,
            tool_calls=[call],
            finish_reason="tool_calls",
        )
    return LLMResponse(content=step.content, finish_reason="stop")