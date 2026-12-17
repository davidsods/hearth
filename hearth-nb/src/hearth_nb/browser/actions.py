"""Fail-closed browser action classification and tool schemas (HEA-289)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

from nanobot.agent.tools.base import Tool, ToolResult

ActionKind = Literal["click", "fill", "submit"]
ActionClassification = Literal["read", "needs_confirm"]
ACTION_REFUSAL = (
    "TOOL_ERROR: Browser action needs confirmation, which is not available yet. No action was run."
)
_TARGET_PATTERN = r"^#[A-Za-z][A-Za-z0-9_-]{0,63}$"
_TARGET = re.compile(_TARGET_PATTERN)
_MAX_VALUE = 2048
_SENSITIVE_LINK = re.compile(
    r"submit|purchas|checkout|pay|buy|order|send|post|reply|share|delet|remov|"
    r"unsubscrib|cancel|log[ -]?in|sign[ -]?in|password",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FormSnapshot:
    """Effective destination and ordered fields for this target, captured by the backend."""

    action_url: str
    method: str
    fields: tuple[tuple[str, str], ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class ElementSnapshot:
    """Include the effective form for both form-associated elements and descendants."""

    target: str
    tag: str
    attrs: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    form: FormSnapshot | None = None
    label: str = ""
    # For fragments this also attests that the destination ID exists in the document.
    navigation_url: str | None = None


@dataclass(frozen=True)
class BrowserActionSnapshot:
    """Action facts from a known document, with an explicit inertness attestation."""

    url: str
    revision: str
    elements: tuple[ElementSnapshot, ...]
    inert_document: bool = False
    document_id: str = ""

    def find(self, target: str) -> ElementSnapshot | None:
        matches = [element for element in self.elements if element.target == target]
        return matches[0] if len(matches) == 1 else None


def classify_action(
    snapshot: BrowserActionSnapshot | None, kind: ActionKind, target: object
) -> ActionClassification:
    """Only bare fragment links on proven inert documents qualify as read."""
    if (
        snapshot is None or not snapshot.document_id or not snapshot.revision
        or not isinstance(target, str)
    ):
        return "needs_confirm"
    element = snapshot.find(target)
    if (
        kind == "click"
        and _TARGET.fullmatch(target)
        and element
        and snapshot.inert_document
        and element.form is None
    ):
        attrs = dict(element.attrs)
        href = attrs.get("href", "")
        if (
            element.tag == "a"
            and attrs.keys() <= {"href", "id"}
            and attrs.get("id", target[1:]) == target[1:]
            and len(attrs) == len(element.attrs)
            and _TARGET.fullmatch(href)
            and element.navigation_url == snapshot.url.partition("#")[0] + href
            and not _SENSITIVE_LINK.search(f"{target} {href} {element.label}")
        ):
            try:
                _page_host(snapshot.url)
            except ValueError:
                pass
            else:
                return "read"
    return "needs_confirm"


def _valid_value(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= _MAX_VALUE
        and not re.search(r"[\x00\ud800-\udfff]", value)
    )


def _validate_action_args(kind: ActionKind, args: dict[str, Any]) -> None:
    target, value = args.get("target"), args.get("value")
    required = {"target", "value"} if kind == "fill" else {"target"}
    if (
        kind not in {"click", "fill", "submit"}
        or args.keys() != required
        or not isinstance(target, str)
        or not _TARGET.fullmatch(target)
        or (kind == "fill" and not _valid_value(value))
    ):
        raise ValueError("Invalid browser action arguments")


def _page_host(url: str) -> str:
    parsed = urlsplit(url)
    _ = parsed.port  # Validate any explicit port.
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or "\\" in url
        or any(char.isspace() or ord(char) < 32 or char == "\x7f" for char in url)
    ):
        raise ValueError("Invalid browser action URL")
    return parsed.hostname


class _BrowserActionTool(Tool):
    kind: ActionKind

    @property
    def name(self) -> str:
        return f"browser_{self.kind}"

    @property
    def parameters(self) -> dict[str, Any]:
        properties: dict[str, Any] = {
            "target": {"type": "string", "pattern": _TARGET_PATTERN, "maxLength": 65},
        }
        if self.kind == "fill":
            properties["value"] = {"type": "string", "maxLength": _MAX_VALUE}
        return {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        }

    def validate_params(self, params: dict[str, Any]) -> list[str]:
        # The registry can reject arguments before reaching execute.
        classify_action(None, self.kind, params.get("target") if isinstance(params, dict) else None)
        return super().validate_params(params)

    async def execute(self, **kwargs: Any) -> ToolResult:
        # Live sessions supply no code-checkable snapshot for action classification.
        classification = classify_action(None, self.kind, kwargs.get("target"))
        try:
            _validate_action_args(self.kind, kwargs)
        except ValueError:
            return ToolResult.error("TOOL_ERROR: Invalid browser action arguments.")
        if classification == "needs_confirm":
            return ToolResult.error(ACTION_REFUSAL)
        return ToolResult.error("TOOL_ERROR: Browser action execution is not available yet. No action was run.")


class BrowserClickTool(_BrowserActionTool):
    kind = "click"
    description = "Click an element reference on the current browser page."


class BrowserFillTool(_BrowserActionTool):
    kind = "fill"
    description = "Fill a named browser field by element reference."


class BrowserSubmitTool(_BrowserActionTool):
    kind = "submit"
    description = "Submit a form by element reference on the current browser page."
