"""Fail-closed browser action classification and tool schemas (HEA-289)."""

from __future__ import annotations

import re
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.browser.content import browser_display_url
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


async def execute_claimed_action(store, approval_id: str, key: tuple[str, str], plan: dict) -> str:
    from hearth_nb.approvals_store import BROWSER_NOT_EXECUTED
    from hearth_nb.browser.runtime import hold_browser_session, take_browser_session
    session = take_browser_session(key)
    message = BROWSER_NOT_EXECUTED
    try:
        with suppress(Exception):  # Browser exceptions may contain private values.
            kind, args = plan["kind"], plan["args"]
            live = await session.action_snapshot(args["target"]) if session and nb_browser_actions_enabled() else None
            if live and asdict(live) == plan["snapshot"] and nb_browser_actions_enabled():
                message = "TOOL_ERROR: Browser action completion could not be verified."
                if (outcome := await session.perform_action(kind, args, live)) is False:
                    message = BROWSER_NOT_EXECUTED
                elif outcome is True:
                    link = kind == "click" and plan["link"]
                    message = "Link request succeeded. Open a page to start a new session." if link else "Browser action completed."
                    if kind != "submit" and not link:
                        hold_browser_session(key, session)
                        session = None
    finally:
        try:
            store.record_browser_outcome(approval_id, message)
        finally:
            if session:
                with suppress(Exception):
                    await session.close()
    return message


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
        from hearth_nb.browser.runtime import browser_session, hold_browser_session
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
        fields = form.fields if form else ()
        # HEA-347: 1-3 char values (e.g. a default checkbox "on") match ordinary prompt text, so ignore them.
        values = tuple(" ".join(raw.casefold().split()) for raw in (value, *(raw for _, raw in fields))
                       if len(raw.strip()) >= 4)

        def overlaps(text: str) -> bool:
            text = " ".join(text.casefold().split())
            for value in values:
                if value in text or value[:4] in text or value[-4:] in text:
                    return True
            return False

        def redact(text: str) -> str:
            if overlaps(text):
                return ""
            clean = redact_secrets(" ".join(sanitize_document_text(text).split()))
            return "" if overlaps(clean) or overlaps(clean[:240]) else clean[:240]

        def redact_url(url: str) -> str:
            # HEA-346: check the full path (with ";" params) before display shortens it.
            return "" if overlaps(url.partition("#")[0].partition("?")[0]) else redact(browser_display_url(url))

        try:
            page = snapshot.url
            action = form.action_url if form else element.navigation_url or page
            _page_host(page)
            metadata = {
                "kind": redact(self.kind), "host": redact(_page_host(action)), "target": redact(target),
                "page": redact_url(page), "form_action": redact_url(action) if form else None,
                "method": redact(form.method) if form else None,
                "fields": [(redact(name), len(raw)) for name, raw in fields],
                "field_label": redact(dict(element.attrs).get("name") or target),
                "value_length": len(value) if self.kind == "fill" else None,
            }
            summary = f"Browser {self.kind} {metadata['target']} on {metadata['page']}"
            destination = browser_display_url(action)
            if form:
                summary += f"\nForm {metadata['method']} {metadata['form_action']}"
            elif element.tag == "a":
                summary += f"\nLink {destination}"
            # HEA-346: refuse if display would shorten the path (";" params, encoded "?"/"#").
            full_path = action.partition("#")[0].partition("?")[0]
            if (not destination or redact_url(action) != destination or destination != full_path
                    or overlaps(summary)
                    or self.kind == "submit" and not form or element.tag == "a" and not element.navigation_url):
                raise ValueError("Browser summary cannot be displayed")
            user_id = current_approval_user_id("")
            prompt = gate.request(
                chat_id, action_type=self.name, impact=ImpactTag.OUTBOUND, user_id=user_id,
                summary=summary, payload=metadata, private_plan={
                    "kind": self.kind, "args": dict(args), "link": element.tag == "a",
                    "snapshot": asdict(snapshot), "values": {chat_id: values}},
            )
        except Exception:
            prompt = ACTION_REFUSAL
        result = f"APPROVAL_REQUIRED — do not claim the action completed. Tell the user: {prompt}"
        if not prompt or any(raw in " ".join(result.casefold().split()) for raw in values):
            return ToolResult("" if any(raw in "approval_required" for raw in values) else "APPROVAL_REQUIRED")
        if prompt.startswith("I need your approval") and snapshot.document_id and snapshot.revision:
            hold_browser_session((chat_id, user_id), browser_session())
        return ToolResult(result) if prompt.startswith("I need your approval") else ToolResult.error(prompt)


class BrowserClickTool(_BrowserActionTool):
    kind = "click"
    description = "Click an element reference on the current browser page."


class BrowserFillTool(_BrowserActionTool):
    kind = "fill"
    description = "Fill a named browser field by element reference."


class BrowserSubmitTool(_BrowserActionTool):
    kind = "submit"
    description = "Submit a form by element reference on the current browser page."
