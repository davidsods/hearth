"""Fail-closed browser action classification and tool schemas (HEA-289)."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.flags import nb_browser_actions_enabled

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate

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
        return ["Invalid browser action arguments."] if super().validate_params(params) else []

    async def execute(self, **kwargs: Any) -> ToolResult:
        return await self.execute_with_gate(None, "", kwargs)

    async def execute_with_gate(self, gate: ApprovalGate | None, chat_id: str, args: dict) -> ToolResult:
        from hearth_nb.approvals import ImpactTag, current_approval_user_id
        from hearth_nb.browser.runtime import browser_session
        from hearth_nb.documents.sanitize import sanitize_document_text
        from hearth_nb.secret_redaction import redact_secrets

        target = args.get("target")
        snapshot = None
        if gate is not None and nb_browser_actions_enabled() and isinstance(target, str) and _TARGET.fullmatch(target):
            try:
                snapshot = await browser_session().action_snapshot(target)
            except Exception:
                pass  # Inspection errors can include page or field contents.
        classification = classify_action(snapshot, self.kind, target)
        try:
            _validate_action_args(self.kind, args)
        except ValueError:
            return ToolResult.error("TOOL_ERROR: Invalid browser action arguments.")
        if classification != "needs_confirm":
            return ToolResult.error("TOOL_ERROR: Browser action execution is not available yet. No action was run.")
        element = snapshot.find(target) if snapshot is not None else None
        if element is None or gate is None:
            return ToolResult.error(ACTION_REFUSAL)
        form, value = element.form, args.get("value", "")
        values = {value, *(raw for _, raw in (form.fields if form else ()))}
        values = (values | {" ".join(raw.split()) for raw in values}) - {""}
        placeholder = "" if any(raw in "[redacted]" for raw in values) else "[redacted]"

        def mask(text: str) -> str:
            return placeholder if any(raw in text for raw in values) else text

        def redact(text: str) -> str:
            return mask(redact_secrets(" ".join(sanitize_document_text(text).split()))[:240])

        try:
            page = snapshot.url
            action = form.action_url if form else element.navigation_url or page
            _page_host(page)
            metadata = {
                "kind": self.kind, "host": redact(_page_host(action)), "target": redact(target),
                "page": redact(urlsplit(page)._replace(query="", fragment="").geturl()),
                "form_action": redact(urlsplit(action)._replace(query="", fragment="").geturl()) if form else None,
                "method": redact(form.method) if form else None,
                "fields": [(redact(name), len(raw)) for name, raw in form.fields] if form else [],
                "field_label": redact(element.label or dict(element.attrs).get("name") or target),
                "value_length": len(value) if self.kind == "fill" else None,
            }
            summary = f"Browser {self.kind} {metadata['target']} on {metadata['page']}"
            if form:
                summary += f"\nForm {metadata['method']} {metadata['form_action']}"
            if self.kind == "fill":
                summary += f"\n{metadata['field_label']}: <{len(value)} characters>"
            prompt = gate.request(
                chat_id, action_type=self.name, impact=ImpactTag.OUTBOUND, user_id=current_approval_user_id(""),
                summary=mask(summary), payload=metadata,
                private_plan={"kind": self.kind, "args": args, "page": page, "element": asdict(element)},
            )
        except Exception:
            prompt = ACTION_REFUSAL
        if not prompt.startswith("I need your approval"):
            return ToolResult.error(mask(prompt))
        result = f"APPROVAL_REQUIRED — do not claim the action completed. Tell the user: {prompt}"
        return ToolResult(mask("APPROVAL_REQUIRED") if any(raw in result for raw in values) else result)


class BrowserClickTool(_BrowserActionTool):
    kind = "click"
    description = "Click an element reference on the current browser page."


class BrowserFillTool(_BrowserActionTool):
    kind = "fill"
    description = "Fill a named browser field by element reference."


class BrowserSubmitTool(_BrowserActionTool):
    kind = "submit"
    description = "Submit a form by element reference on the current browser page."
