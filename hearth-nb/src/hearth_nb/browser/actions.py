"""Fail-closed browser action classification and tool schemas (HEA-289)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

from nanobot.agent.tools.base import Tool, ToolResult
from hearth_nb.flags import nb_browser_actions_enabled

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


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _plan(snapshot: BrowserActionSnapshot, kind: ActionKind, args: dict) -> dict:
    element = snapshot.find(args["target"])
    if element is None or not snapshot.document_id or not snapshot.revision:
        raise ValueError("Unverified browser target")
    form = element.form
    destination = (form.action_url if form else element.navigation_url) or snapshot.url
    _page_host(snapshot.url)
    return {
        "kind": kind, "args": args, "host": _page_host(destination), "page": snapshot.url,
        "document": snapshot.document_id, "snapshot": _digest(asdict(snapshot)),
        "destination": destination, "method": form.method if form else "GET" if element.navigation_url else None,
        "fields": [list(pair) for pair in form.fields] if form else [],
        "field": dict(element.attrs).get("name") if kind == "fill" else None,
    }


_CHANGED = "Browser action refused. The approved page or action is no longer available."
_FAILED = "Browser action did not finish successfully."
_DONE = "Browser action completed."


def _execute_claimed_action(gate, row) -> str:
    from hearth_nb.browser.runtime import held_browser_session

    kind = row.tool.removeprefix("browser_")
    held = held_browser_session((gate, row.chat_id, row.user_id))
    if not nb_browser_actions_enabled() or held is None:
        classify_action(None, kind, None)
        return _CHANGED
    backend, loop, _ = held

    async def run() -> str:
        from hearth_nb.egress_policy import _APPROVED_BROWSER_EGRESS, user_egress_tool

        plan = row.args["plan"]
        args = plan["args"]
        snapshot, classification = await _classify_live(backend, kind, args["target"])
        if (classification != "needs_confirm" or _digest(plan) != row.args["plan_hash"]
                or snapshot is None or snapshot.find(args["target"]) is None
                or _plan(snapshot, kind, args) != plan):
            return _CHANGED
        grant = [row.tool, plan["host"]]
        token = _APPROVED_BROWSER_EGRESS.set(grant)
        try:
            with user_egress_tool(row.tool, declared_hosts=(plan["host"],)):
                return _DONE if await backend.perform_action(kind, args, snapshot) else _FAILED
        finally:
            grant[:] = ["", ""]
            _APPROVED_BROWSER_EGRESS.reset(token)

    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is not None:
        return _CHANGED  # Channel handlers dispatch the synchronous gate off-loop.
    try:
        if loop.is_running():
            return asyncio.run_coroutine_threadsafe(run(), loop).result()
        return asyncio.run(run())
    except Exception:
        classify_action(None, kind, None)
        return _FAILED


async def _classify_live(backend, kind, target):
    snapshot = None
    if hasattr(backend, "action_snapshot") and isinstance(target, str) and _TARGET.fullmatch(target):
        try:
            snapshot = await backend.action_snapshot(target)
        except Exception:
            pass  # A failed inspection cannot authorize an action.
    return snapshot, classify_action(snapshot, kind, target)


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
        return await self.execute_with_gate(None, "", kwargs)

    async def execute_with_gate(self, gate, chat_id: str, kwargs: dict) -> ToolResult:
        from hearth_nb.approvals import ImpactTag, current_approval_user_id
        from hearth_nb.browser.runtime import browser_session, hold_browser_session

        target = kwargs.get("target")
        backend = browser_session() if gate is not None and nb_browser_actions_enabled() else None
        snapshot, classification = await _classify_live(backend, self.kind, target)
        try:
            _validate_action_args(self.kind, kwargs)
        except ValueError:
            return ToolResult.error("TOOL_ERROR: Invalid browser action arguments.")
        if snapshot is None or gate is None:
            return ToolResult.error(ACTION_REFUSAL)
        try:
            plan = _plan(snapshot, self.kind, kwargs)
            if classification == "read":
                return ToolResult(_DONE) if await backend.perform_action(self.kind, kwargs, snapshot) else ToolResult.error(_CHANGED)
            uid = current_approval_user_id(chat_id)
            pending = gate.get_pending(chat_id)
            if pending and pending.user_id != uid:
                return ToolResult.error(ACTION_REFUSAL)
            details = {key: plan[key] for key in ("host", "page", "destination", "method", "field", "fields", "args")}
            summary = f"Browser {self.kind}\n{json.dumps(details, indent=2)}"
            payload = {"plan": plan, "plan_hash": _digest(plan)}
            gate.request(chat_id, action_type=self.name, impact=ImpactTag.OUTBOUND, summary=summary, payload=payload)
            pending = gate.get_pending(chat_id)
            if pending and pending.action_type == self.name and pending.payload.get("plan_hash") == payload["plan_hash"]:
                hold_browser_session((gate, chat_id, uid), backend)
                return ToolResult("APPROVAL_REQUIRED — the channel will deliver the browser confirmation.")
        except Exception:
            pass  # Backend and storage errors may contain field values.
        return ToolResult.error(ACTION_REFUSAL)


class BrowserClickTool(_BrowserActionTool):
    kind = "click"
    description = "Click an element reference on the current browser page."


class BrowserFillTool(_BrowserActionTool):
    kind = "fill"
    description = "Fill a named browser field by element reference."


class BrowserSubmitTool(_BrowserActionTool):
    kind = "submit"
    description = "Submit a form by element reference on the current browser page."
