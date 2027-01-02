"""Fail-closed browser action classification and tool schemas (HEA-289)."""

from __future__ import annotations

import re
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.browser.content import browser_display_url
from hearth_nb.browser.handoff import (
    ACTION_LINK, SUBMIT, control_barrier, handoff_url, manual_handoff, navigation_barrier, page_barrier,
)
from hearth_nb.flags import nb_browser_actions_enabled, nb_browser_click_by_name_enabled, nb_browser_form_controls_enabled
from hearth_nb.scheduled_tasks.guard import scheduled_run_active

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate

ActionKind = Literal["click", "fill", "submit"]
ActionClassification = Literal["read", "needs_confirm"]
ACTION_REFUSAL = (
    "TOOL_ERROR: Browser action needs confirmation, which is not available yet. No action was run."
)
_TARGET_PATTERN = r"^#[A-Za-z][A-Za-z0-9_-]{0,63}$"
_TARGET = re.compile(_TARGET_PATTERN)
_CLICK_LABEL = re.compile(r"^label:(?:[Nn][Ee][Xx][Tt]|[Cc][Oo][Nn][Tt][Ii][Nn][Uu][Ee])$")
_FILL_LABEL = r"^label:[^\r\n]{1,120}$"
_NAMED_LABEL = re.compile(_FILL_LABEL)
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
        or not (_TARGET.fullmatch(target) or (
            kind == "click" and nb_browser_click_by_name_enabled() and _NAMED_LABEL.fullmatch(target) and _valid_value(target)
        ) or (
            nb_browser_form_controls_enabled() and (
                kind == "fill" and re.fullmatch(_FILL_LABEL, target) and _valid_value(target)
                or kind == "click" and _CLICK_LABEL.fullmatch(target)
            )
        ))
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


def _action_barrier(kind: ActionKind, element: ElementSnapshot | None, page: Any) -> str:
    if page and (step := page_barrier(page.url, page.html, page.text)):
        return step
    if element:
        attrs = dict(element.attrs)
        identity = " ".join(attrs.get(key, "") for key in ("type", "name", "id", "autocomplete", "aria-label"))
        destination = element.form.action_url if element.form else element.navigation_url or ""
        if step := control_barrier(f"{element.target} {identity} {element.label}") or navigation_barrier(destination, final=False):
            return step
        if kind == "click" and element.tag == "a" and element.navigation_url:
            return navigation_barrier(element.navigation_url, element.label) or ACTION_LINK
        field_type = attrs.get("type", "").lower()
        if kind == "click" and element.form and (
            field_type in {"submit", "image"} or element.tag == "button" and field_type not in {"button", "reset"}
        ):
            return SUBMIT
    return SUBMIT if kind == "submit" else ""


async def execute_claimed_action(store, approval_id: str, key: tuple[str, str], plan: dict) -> str:
    from hearth_nb.approvals_store import BROWSER_NOT_EXECUTED
    from hearth_nb.browser.runtime import hold_browser_session, take_browser_session
    session = None if scheduled_run_active() else take_browser_session(key)
    message = BROWSER_NOT_EXECUTED
    try:
        with suppress(Exception):  # Browser exceptions may contain private values.
            kind, args = plan["kind"], plan["args"]
            if nb_browser_actions_enabled() and (kind == "submit" or plan.get("link")):
                return (message := manual_handoff(plan["snapshot"]["url"], SUBMIT if kind == "submit" else ACTION_LINK))
            live = await session.action_snapshot(args["target"]) if session and nb_browser_actions_enabled() else None
            if live and asdict(live) == plan["snapshot"] and nb_browser_actions_enabled():
                if not (element := live.find(args["target"])):
                    return message
                if step := _action_barrier(kind, element, getattr(session, "page", None)):
                    return (message := manual_handoff(live.url, step, origin_only=kind == "fill"))
                message = "TOOL_ERROR: Browser action completion could not be verified."
                if (outcome := await session.perform_action(kind, args, live)) is False:
                    message = BROWSER_NOT_EXECUTED
                elif outcome is True:
                    message = "Browser action completed."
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
        pattern, max_length = _TARGET_PATTERN, 65
        if nb_browser_form_controls_enabled() and self.kind != "submit":
            label_pattern = _FILL_LABEL if self.kind == "fill" else _CLICK_LABEL.pattern
            pattern, max_length = f"(?:{pattern}|{label_pattern})", 126
        if self.kind == "click" and nb_browser_click_by_name_enabled():
            pattern, max_length = f"(?:{pattern}|{_NAMED_LABEL.pattern})", 126
        properties: dict[str, Any] = {
            "target": {"type": "string", "pattern": pattern, "maxLength": max_length},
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
        from hearth_nb.browser.runtime import browser_host_scope, browser_session, hold_browser_session
        from hearth_nb.documents.sanitize import sanitize_document_text
        from hearth_nb.secret_redaction import redact_secrets

        target = args.get("target")
        if scheduled_run_active():
            return ToolResult.error("TOOL_ERROR: Browser tools require an interactive turn.")
        from hearth_nb.browser.runtime import signed_in_profile_turn_refusal

        if refusal := signed_in_profile_turn_refusal():
            return ToolResult.error(refusal)
        scope = browser_host_scope()
        if scope and scope.handoff:
            return ToolResult.error(scope.handoff)
        session = browser_session() if gate is not None else None
        named_control = self.kind == "click" and scope and (
            scope.tick_requested or scope.named_control_note or scope.named_control_tried
        )
        snapshot = None
        if (not named_control and session is not None and nb_browser_actions_enabled()
                and isinstance(target, str) and _TARGET.fullmatch(target)):
            try:
                snapshot = await session.action_snapshot(target)
            except Exception:
                pass  # Inspection errors can include page or field contents.
        if scope and scope.handoff:
            return ToolResult.error(scope.handoff)
        classification = classify_action(snapshot, self.kind, target)
        try:
            _validate_action_args(self.kind, args)
        except ValueError:
            return ToolResult.error("TOOL_ERROR: Invalid browser action arguments.")
        if classification != "needs_confirm":
            return ToolResult.error("TOOL_ERROR: Browser action execution is not available yet. No action was run.")
        if scope and named_control:
            from hearth_nb.browser.evidence import LINK_CLICK_MANY
            from hearth_nb.browser.scope import NAMED_CONTROL_UNAVAILABLE

            if scope.named_control_tried:
                return ToolResult.error("TOOL_ERROR: The requested browser action has already been attempted.")
            if not scope.named_control_target or target.casefold() != scope.named_control_target:
                reason = LINK_CLICK_MANY if scope.named_control_note == LINK_CLICK_MANY else NAMED_CONTROL_UNAVAILABLE
                return ToolResult.error(f"TOOL_ERROR: {reason}")
            result = f"TOOL_ERROR: {NAMED_CONTROL_UNAVAILABLE}"
            if nb_browser_click_by_name_enabled() and hasattr(session, "perform_named_control"):
                scope.named_control_tried = True
                try:
                    result = await session.perform_named_control(scope)
                except Exception:  # Browser errors may include private page data.
                    if scope.failure:
                        result = f"TOOL_ERROR: {scope.failure}"
            return ToolResult.error(result) if scope.handoff or result.startswith("TOOL_ERROR:") else ToolResult(result)
        if self.kind == "click" and _NAMED_LABEL.fullmatch(target) and not (
            nb_browser_form_controls_enabled() and _CLICK_LABEL.fullmatch(target)
        ):
            return ToolResult.error(ACTION_REFUSAL)
        element = snapshot.find(target) if snapshot is not None else None
        page_state = getattr(session, "page", None)
        url = snapshot.url if snapshot else page_state.url if page_state else scope.last_page if scope else ""
        if gate is not None and nb_browser_actions_enabled() and (step := _action_barrier(self.kind, element, page_state)):
            if step == SUBMIT and element and element.form:
                destination = element.form.action_url
                with suppress(ValueError):
                    _page_host(destination)
                    site = handoff_url(destination, origin_only=True)
                    if site.startswith(("http://", "https://")) and (not scope or scope.mask_reply(site) == site):
                        step += f" Submitting the form will send it to {site}."
            handoff = scope.stop if scope else manual_handoff
            return ToolResult.error(handoff(url, step, origin_only=self.kind == "fill"))
        attrs = dict(element.attrs) if element else {}
        if nb_browser_form_controls_enabled() and session is not None and scope and (
            target.startswith("label:") or element and (
                self.kind == "fill" and (element.tag == "select" or attrs.get("type", "").lower() in {"date", "radio", "checkbox"})
                or self.kind == "click" and (
                    element.tag == "button" or element.tag == "input" and attrs.get("type", "").lower() in {"button", "reset"}
                )
            )
        ):
            from hearth_nb.browser.form_controls import UNVERIFIED

            try:
                result = await session.perform_form_action(scope, self.kind, args)
            except Exception:  # Browser failures can contain private field and page content.
                result = scope.form_problem(target, UNVERIFIED, uncertain=True)
            return ToolResult.error(result) if scope.handoff or result.startswith("TOOL_ERROR:") else ToolResult(result)
        if scope and scope.named_clicks and self.kind == "click" and (refusal := scope.named_box_refusal(url, target)):
            return ToolResult.error(f"TOOL_ERROR: {refusal}")
        if scope and scope.actions_enabled and scope.edit_target_named(self.kind):
            key = scope.local_edit_key(url, self.kind, target, args.get("value"))
            if key is None:
                scope.edit_refused = True
                return ToolResult.error("TOOL_ERROR: Use the exact control and value on the requested page.")
            if key in scope.edits:
                if scope.edits[key]:
                    return ToolResult("The requested local edit was already completed. No form was submitted.")
                return ToolResult.error("TOOL_ERROR: The previous edit could not be verified and cannot be retried.")
            scope.edits[key] = False  # A call that fails, raises or is cancelled cannot be retried.
            local = element and (
                self.kind == "fill" and element.tag in {"input", "textarea"}
                or self.kind == "click" and element.tag == "input" and attrs.get("type") in {"checkbox", "radio"}
            )
            if local and hasattr(session, "perform_local_action"):
                with suppress(Exception):  # Never echo the value or retry a possibly applied edit.
                    local_args = args
                    if self.kind == "fill":
                        value = scope.resolve_local_fill(key, args["value"])
                        if not _valid_value(value):
                            return ToolResult.error("TOOL_ERROR: The requested saved detail is unavailable.")
                        local_args = {**args, "value": value}
                    if await session.perform_local_action(self.kind, local_args, snapshot):
                        scope.note_local_action(key)
                        state = ""
                        if self.kind == "click" and hasattr(session, "visible_control_state"):
                            with suppress(Exception):
                                state = scope.mask_filled(await session.visible_control_state(target))
                        return ToolResult(f"{scope.completed_actions[-1]}. No form was submitted.{state}")
            scope.failure = "I could not verify the requested browser edit. Reopen the page and inspect its current controls."
            return ToolResult.error(f"TOOL_ERROR: {scope.failure}")
        if element is None or gate is None:
            return ToolResult.error(ACTION_REFUSAL)
        form, value = element.form, args.get("value", "")
        if self.kind == "fill" and value.startswith("saved:"):
            return ToolResult.error(ACTION_REFUSAL)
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
            display_target = redact(target)
            if self.kind == "click" and display_target != target:
                return ToolResult.error(
                    "TOOL_ERROR: I can't safely show the click target for approval. No click was made."
                )
            metadata = {
                "kind": redact(self.kind), "host": redact(_page_host(action)), "target": display_target,
                "page": redact_url(page), "form_action": redact_url(action) if form else None,
                "method": redact(form.method) if form else None,
                "fields": [(redact(name), len(raw)) for name, raw in fields],
                "field_label": redact(dict(element.attrs).get("name") or target),
                "value_length": len(value) if self.kind == "fill" else None,
            }
            summary = f"Browser {self.kind} {metadata['target']} on {metadata['page']}"
            destination = browser_display_url(action)
            if self.kind == "click" and element.tag == "input" and attrs.get("type", "").lower() == "checkbox":
                label = redact(element.label) or display_target
                summary = f"Browser click on {metadata['page']} will tick or untick the {label} box."
            elif form:
                summary += f"\nForm {metadata['method']} {metadata['form_action']}"
            # HEA-346: refuse if display would shorten the path (";" params, encoded "?"/"#").
            full_path = action.partition("#")[0].partition("?")[0]
            if (not destination or redact_url(action) != destination or destination != full_path
                    or overlaps(summary)
                    or element.tag == "a"):
                raise ValueError("Browser summary cannot be displayed")
            user_id = current_approval_user_id("")
            prompt = gate.request(
                chat_id, action_type=self.name, impact=ImpactTag.OUTBOUND, user_id=user_id,
                summary=summary, payload=metadata, private_plan={
                    "kind": self.kind, "args": dict(args), "link": False,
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
    description = (
        "Fill a named browser field by element reference. If the user asks to fill it with saved detail KEY, "
        "pass saved:KEY as the value."
    )


class BrowserSubmitTool(_BrowserActionTool):
    kind = "submit"
    description = "Submit a form by element reference on the current browser page."
