"""Snapshot-bound browser action plans and execution guards (HEA-289)."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.approvals import current_approval_user_id
from hearth_nb.approvals_store import ApprovalsStore, ApprovalStatus
from hearth_nb.browser.backend import BrowserBackend
from hearth_nb.browser.flags import nb_browser_actions_enabled
from hearth_nb.browser.runtime import browser_chat_id, browser_host_scope, browser_session
from hearth_nb.egress_policy import user_egress_tool

ActionKind = Literal["click", "fill", "submit"]
ActionClassification = Literal["read", "needs confirm"]
ACTION_REFUSAL = "TOOL_ERROR: Browser action requires a claimed approval. No action was run."
ACTION_FINGERPRINT_KEY = "browser_action_fingerprint"
_TARGET_PATTERN = r"^#[A-Za-z][A-Za-z0-9_-]{0,63}$"
_TARGET = re.compile(_TARGET_PATTERN)
_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.:\[\]-]{0,63}")
_MAX_VALUE = 2048
_MAX_FIELDS = 16
_ACTION_TTL = timedelta(minutes=5)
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
    """Backend-owned DOM snapshot. Its revision must change when the DOM changes.

    Inert means the backend verified the absence of scripts, listeners (including
    delegated handlers), base URL overrides and other active document behavior.
    """

    url: str
    revision: str
    elements: tuple[ElementSnapshot, ...]
    inert_document: bool = False
    document_id: str = ""

    def find(self, target: str) -> ElementSnapshot | None:
        matches = [element for element in self.elements if element.target == target]
        return matches[0] if len(matches) == 1 else None


@dataclass(frozen=True)
class PlannedBrowserAction:
    kind: ActionKind
    target: str
    page_url: str
    host: str
    form_action_url: str | None
    method: str | None
    fields: tuple[tuple[str, str], ...] = field(repr=False)
    snapshot_revision: str
    element_digest: str
    classification: ActionClassification
    document_id: str
    destination_url: str | None
    destination_host: str | None

    def fingerprint(self) -> str:
        return _fingerprint(asdict(self))


def _fingerprint(data: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def classify_action(
    snapshot: BrowserActionSnapshot | None, kind: ActionKind, target: str
) -> ActionClassification:
    """Only bare fragment links on proven inert documents qualify as read."""
    if snapshot is None or not snapshot.document_id or not snapshot.revision:
        return "needs confirm"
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
    return "needs confirm"


def _valid_value(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= _MAX_VALUE
        and not re.search(r"[\x00\ud800-\udfff]", value)
    )


def _action_args(kind: ActionKind, args: dict[str, Any]) -> tuple[str, str | None]:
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
    return target, value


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


def plan_browser_action(
    snapshot: BrowserActionSnapshot, kind: ActionKind, **args: Any
) -> PlannedBrowserAction:
    """Bind the validated tool arguments to an element on the current page."""
    target, value = _action_args(kind, args)
    element = snapshot.find(target)
    if element is None or not snapshot.revision:
        raise ValueError("Browser action target is unavailable")
    form = element.form
    fields = form.fields if form else ()
    if kind == "submit" and (element.tag != "form" or form is None):
        raise ValueError("Browser submit requires a form target")
    if form:
        _page_host(form.action_url)
        if form.method not in {"GET", "POST"}:
            raise ValueError("Unsupported browser form method")
    if len(fields) > _MAX_FIELDS or any(
        not _FIELD_NAME.fullmatch(name) or not _valid_value(text) for name, text in fields
    ):
        raise ValueError("Invalid browser action fields")
    if kind == "fill":
        name = dict(element.attrs).get("name", "")
        if element.tag not in {"input", "textarea"} or value is None or not _FIELD_NAME.fullmatch(name):
            raise ValueError("Browser fill requires a named input or textarea")
        fields = ((name, value),)
    destination = None
    method = None
    input_type = dict(element.attrs).get("type", "").lower()
    submits_form = (
        (element.tag == "button" and input_type in {"", "submit"})
        or (element.tag == "input" and input_type == "submit")
    )
    if form and (kind != "click" or submits_form):
        destination, method = form.action_url, form.method
    elif kind == "click" and element.tag == "a" and form is None:
        destination = element.navigation_url
        method = "GET" if destination else None
    return PlannedBrowserAction(
        kind, target, snapshot.url, _page_host(snapshot.url),
        form.action_url if form else None, method, fields,
        snapshot.revision, _fingerprint(asdict(element)), classify_action(snapshot, kind, target),
        snapshot.document_id, destination, _page_host(destination) if destination else None,
    )


@dataclass(frozen=True)
class BrowserActionClaim:
    """Approval reference from a code-side verifier. The tool must win the SQLite claim."""

    store: ApprovalsStore
    approval_id: str


class _BrowserActionTool(Tool):
    kind: ActionKind

    def __init__(self, *, get_claim: Callable[[], BrowserActionClaim | None] | None = None):
        self._get_claim = get_claim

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

    async def execute(self, **kwargs: Any) -> ToolResult:
        try:
            _action_args(self.kind, kwargs)
        except ValueError:
            return ToolResult.error("TOOL_ERROR: Invalid browser action arguments.")
        if not nb_browser_actions_enabled() or self._get_claim is None:
            return ToolResult.error(ACTION_REFUSAL)
        try:
            claim = self._get_claim()
            if not isinstance(claim, BrowserActionClaim):
                return ToolResult.error(ACTION_REFUSAL)
            chat_id = browser_chat_id()
            # Require the authenticated sender binding, even in chats with a missing sender.
            user_id = current_approval_user_id("")
            if not chat_id or not user_id:
                return ToolResult.error(ACTION_REFUSAL)
            row = claim.store.get_by_id(claim.approval_id)
            if (
                row is None or row.status != ApprovalStatus.PENDING.value or row.tool != self.name
                or row.chat_id != chat_id or row.user_id != user_id
                or not row.extra.get("confirm_delivered_at")
            ):
                return ToolResult.error(ACTION_REFUSAL)
            expiry = min(
                datetime.fromisoformat(row.expires_at),
                datetime.fromisoformat(row.created_at) + _ACTION_TTL,
            )
            if datetime.now(UTC) >= expiry:
                return ToolResult.error(ACTION_REFUSAL)
            session, scope = browser_session(), browser_host_scope()
            if not isinstance(session, BrowserBackend) or session.page is None or scope is None:
                return ToolResult.error(ACTION_REFUSAL)
            page = session.page
            snapshot = page.action_snapshot
            if (
                snapshot is None or snapshot.url != page.url
                or not page.document_id or snapshot.document_id != page.document_id
            ):
                return ToolResult.error(ACTION_REFUSAL)
            plan = plan_browser_action(snapshot, self.kind, **kwargs)
            if (
                not plan.destination_url or not plan.destination_host or not plan.method
                or plan.fingerprint() != row.args.get(ACTION_FINGERPRINT_KEY)
                or not scope.may_request_host(plan.host)
                or not scope.may_request_host(plan.destination_host)
            ):
                return ToolResult.error(ACTION_REFUSAL)
            result, claimed = claim.store.claim_for_execution(row.id, chat_id=chat_id, user_id=user_id)
            if result != "ok":
                return ToolResult.error(ACTION_REFUSAL)
        except (ValueError, TypeError, OverflowError, sqlite3.Error):
            return ToolResult.error(ACTION_REFUSAL)

        outcome = ToolResult.error("TOOL_ERROR: Browser action did not complete.")
        try:
            if (
                claimed != replace(row, status=ApprovalStatus.APPROVED.value)
                or datetime.now(UTC) >= expiry or session.page is not page
                or page.action_snapshot is not snapshot or page.document_id != plan.document_id
            ):
                outcome = ToolResult.error(ACTION_REFUSAL)
                return outcome
            with user_egress_tool(self.name, declared_hosts=(plan.host, plan.destination_host)):
                if await session.execute_action(plan, page=page, scope=scope) is True:
                    outcome = ToolResult("Browser action executed.")
        except Exception:
            # Backend errors can contain form values or page content.
            pass
        finally:
            # An interrupted or failed hook may have already changed the page. Consume it too.
            claim.store.mark_executed(row.id, str(outcome))
        return outcome


class BrowserClickTool(_BrowserActionTool):
    kind = "click"
    description = "Click an element reference on the current browser page with claimed approval."


class BrowserFillTool(_BrowserActionTool):
    kind = "fill"
    description = "Fill a named browser field by element reference with claimed approval."


class BrowserSubmitTool(_BrowserActionTool):
    kind = "submit"
    description = "Submit a form by element reference on the current browser page with claimed approval."
