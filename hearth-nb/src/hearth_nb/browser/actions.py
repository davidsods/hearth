"""Snapshot-bound browser action plans and execution guards (HEA-289)."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any, Literal
from urllib.parse import urlsplit

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.approvals_store import ApprovalRow, ApprovalsStore, ApprovalStatus
from hearth_nb.browser.backend import BrowserBackend
from hearth_nb.browser.flags import nb_browser_actions_enabled
from hearth_nb.browser.runtime import browser_host_scope, browser_session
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
_EXECUTING: set[str] = set()
_EXECUTION_LOCK = Lock()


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

    def fingerprint(self) -> str:
        return _fingerprint(asdict(self))


def _fingerprint(data: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def classify_action(
    snapshot: BrowserActionSnapshot, kind: ActionKind, target: str
) -> ActionClassification:
    """Only bare fragment links on proven inert documents qualify as read."""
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
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or any(char.isspace() or ord(char) < 32 for char in url)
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
    return PlannedBrowserAction(
        kind, target, snapshot.url, _page_host(snapshot.url),
        form.action_url if form else None, form.method if form else None, fields,
        snapshot.revision, _fingerprint(asdict(element)), classify_action(snapshot, kind, target),
    )


@dataclass(frozen=True)
class BrowserActionClaim:
    """Code-side binding provided only by the owner of a successful saved approval claim."""

    store: ApprovalsStore
    approval_id: str
    chat_id: str
    user_id: str

    def live_row(self, tool_name: str) -> ApprovalRow | None:
        row = self.store.get_by_id(self.approval_id)
        if (
            row is None
            or row.status != ApprovalStatus.APPROVED.value
            or row.tool != tool_name
            or row.chat_id != self.chat_id
            or row.user_id != self.user_id
            or row.extra.get("confirm_shown") is not True
        ):
            return None
        expiry = min(
            datetime.fromisoformat(row.expires_at),
            datetime.fromisoformat(row.created_at) + _ACTION_TTL,
        )
        return row if datetime.now(UTC) < expiry else None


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
            row = claim.live_row(self.name)
            if row is None:
                return ToolResult.error(ACTION_REFUSAL)
            session, scope = browser_session(), browser_host_scope()
            if not isinstance(session, BrowserBackend) or session.page is None or scope is None:
                return ToolResult.error(ACTION_REFUSAL)
            page = session.page
            snapshot = page.action_snapshot
            if snapshot is None or snapshot.url != page.url:
                return ToolResult.error(ACTION_REFUSAL)
            plan = plan_browser_action(snapshot, self.kind, **kwargs)
            action_host = _page_host(plan.form_action_url) if plan.form_action_url else plan.host
            if (
                plan.fingerprint() != row.args.get(ACTION_FINGERPRINT_KEY)
                or not scope.may_request_host(plan.host)
                or not scope.may_request_host(action_host)
            ):
                return ToolResult.error(ACTION_REFUSAL)
            # Serialize use of the claimed row until its terminal outcome is saved.
            with _EXECUTION_LOCK:
                if row.id in _EXECUTING or claim.live_row(self.name) != row:
                    return ToolResult.error(ACTION_REFUSAL)
                _EXECUTING.add(row.id)
        except (ValueError, TypeError, OverflowError, sqlite3.Error):
            return ToolResult.error(ACTION_REFUSAL)

        outcome = ToolResult.error("TOOL_ERROR: Browser action did not complete.")
        try:
            with user_egress_tool(self.name, declared_hosts=tuple(sorted(scope.allowed_hosts()))):
                if await session.execute_action(plan, scope=scope) is True:
                    outcome = ToolResult("Browser action executed.")
        except Exception:
            # Backend errors can contain form values or page content.
            pass
        finally:
            # An interrupted or failed hook may have already changed the page. Consume it too.
            if claim.store.mark_executed(row.id, str(outcome)):
                with _EXECUTION_LOCK:
                    _EXECUTING.discard(row.id)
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
