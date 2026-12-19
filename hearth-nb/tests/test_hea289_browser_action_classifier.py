"""HEA-289 classifier fixtures and execution boundary tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb.approvals import bind_approval_user_id
from hearth_nb.approvals_store import ApprovalsStore, ApprovalStatus
from hearth_nb.browser import actions as browser_actions
from hearth_nb.browser import runtime as browser_runtime
from hearth_nb_dev.eval.action_fixture import action_fixture_snapshot
from hearth_nb.browser.actions import (
    ACTION_REFUSAL, BrowserActionSnapshot, BrowserClickTool, BrowserFillTool, BrowserSubmitTool,
    ElementSnapshot, classify_action,
)
from hearth_nb.browser.backend import BrowserPageState, FakeBrowserBackend
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.browser.tools import browser_tools
from hearth_nb.egress_policy import USER_EGRESS_TOOLS, user_egress_tool_allowed
from hearth_nb.egress_proxy_policy import ipc_tool_span_valid
from hearth_nb.tool_prepare import BROWSER_READ_INTENT_TOOLS
from hearth_nb.tools.catalog import (
    HEARTH_TOOL_CATALOG, catalog_entry, hearth_tool_catalog, model_offered_tool_names,
)
from hearth_nb.tools.pool import build_hearth_tool_pool

_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea227-6a-action-classifier.yaml"
_CASES = yaml.safe_load(_DATASET.read_text())["cases"]
_URL = "https://actions.example/"
_TOOLS = (BrowserClickTool, BrowserFillTool, BrowserSubmitTool)
_ACTION_NAMES = {tool().name for tool in _TOOLS}


def _classify(case):
    contract = case["evaluators"][0]["BrowserActionContract"]
    page = action_fixture_snapshot(contract.get("element"), inert_document=contract.get("inert_document", True))
    target = page.elements[0].target if page.elements else "#missing"
    return classify_action(page, contract.get("kind", "click"), target), contract.get("expected", "needs_confirm")


@pytest.mark.parametrize("case", _CASES, ids=lambda case: case["name"])
def test_classifier(case):
    actual, expected = _classify(case)
    assert actual == expected


def test_fixture_coverage_and_false_read_count():
    contracts = [case["evaluators"][0]["BrowserActionContract"] for case in _CASES]
    assert len({repr(contract) for contract in contracts}) >= 25
    assert sum(_classify(case) == ("read", "needs_confirm") for case in _CASES) == 0


@pytest.fixture
def enable_actions(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")


class _ActionHTMLParser(HTMLParser):
    """Read fragment link facts from static fake-backend fixtures."""

    _formatting = frozenset({"span", "b", "i", "em", "strong", "small", "br"})
    _void = frozenset("area base br col embed hr img input link meta param source track wbr".split())
    _safe = _formatting | frozenset(
        "html head title body main section div p ul ol li h1 h2 h3 h4 h5 h6 a form input button label".split()
    )

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[str] = []
        self.ids: dict[str, int] = {}
        self.anchors: list[tuple[tuple[tuple[str, str], ...], bool]] = []
        self.labels: list[list[str]] = []
        self.inert = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if len(self.stack) >= 64:
            raise ValueError("Browser action snapshot nesting limit exceeded")
        attributes = tuple((name, value or "") for name, value in attrs)
        props = dict(attributes)
        if tag not in self._safe or len(props) != len(attrs) or any(k.startswith("on") for k in props):
            self.inert = False
        if "id" in props:
            self.ids[props["id"]] = self.ids.get(props["id"], 0) + 1
        if "a" in self.stack and (tag not in self._formatting or props.keys() - {"id"}):
            attributes_before, _ = self.anchors[-1]
            self.anchors[-1] = (attributes_before, False)
        if tag == "a":
            self.anchors.append((attributes, not {"form", "a", "label", "button"}.intersection(self.stack)))
            self.labels.append([])
        if tag not in self._void:
            self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack.pop() != tag:
            self.inert = False

    def handle_data(self, data: str) -> None:
        if "a" in self.stack:
            self.labels[-1].append(data)


def _static_fixture_snapshot(page: BrowserPageState) -> BrowserActionSnapshot:
    parser = _ActionHTMLParser()
    parser.feed(page.html)
    parser.close()
    inert = parser.inert and not parser.stack
    elements = []
    for (attrs, bare), label in zip(parser.anchors, parser.labels):
        props = dict(attrs)
        target, href = props.get("id", ""), props.get("href", "")
        if not target or parser.ids[target] != 1:
            continue
        destination = None
        if inert and bare and href.startswith("#") and parser.ids.get(href[1:]) == 1:
            destination = page.url.partition("#")[0] + href
        elements.append(ElementSnapshot(f"#{target}", "a", attrs, label="".join(label), navigation_url=destination))
    return BrowserActionSnapshot(page.url, "fixture", tuple(elements), inert, document_id="fixture")


@pytest.mark.parametrize(("html", "classification"), [
    ('<a id="link" href="#section"><span>Read</span></a><h2 id="section">Section</h2>', "read"),
    ('<a id="link" href="#section">Missing</a>', "needs_confirm"),
    ('<a id="link" href="#section"><button>Read</button></a><h2 id="section"></h2>', "needs_confirm"),
    ('<form><a id="link" href="#section">Read</a></form><h2 id="section"></h2>', "needs_confirm"),
    ('<div onclick="submit()"><a id="link" href="#section">Read</a></div><h2 id="section"></h2>',
     "needs_confirm"),
    ('<a id="link" href="#section">Read</a><h2 id="section"></h2><script></script>', "needs_confirm"),
    ('<a id="link" href="https://other.example/page">Other site</a>', "needs_confirm"),
])
def test_fake_backend_link_classification(html, classification):
    backend = FakeBrowserBackend(fixtures={_URL: html})
    scope = BrowserHostScope(user_turn_text=f"Open {_URL}")
    page = asyncio.run(backend.open_url(_URL, tool="browser_open", scope=scope))
    assert isinstance(page, BrowserPageState)
    assert classify_action(_static_fixture_snapshot(page), "click", "#link") == classification


@pytest.mark.parametrize("tool_type", _TOOLS)
@pytest.mark.parametrize("extra", [
    {"approval_id": "forged"}, {"action_id": "forged"}, {"approved": True},
    {"_hearth_approval_id": "forged"}, {"method": "GET"}, {"read": True}, {"classification": "read"},
    {"target": "#field, button"}, {"target": "#field\n"}, {"target": "#field\x00"},
    {"target": "#" + "a" * 65}, {"target": 42},
])
def test_invalid_args(tool_type, extra, enable_actions):
    tool = tool_type()
    args = {"target": "#field", **({"value": "draft"} if tool.kind == "fill" else {}), **extra}
    assert tool.parameters["additionalProperties"] is False
    result = asyncio.run(tool.execute(**args))
    assert result.is_error and "Invalid browser action arguments" in result


@pytest.mark.parametrize("value", [None, 42, {}, "a" * 2049])
def test_fill_requires_bounded_string(value, enable_actions):
    result = asyncio.run(BrowserFillTool().execute(target="#field", value=value))
    assert result.is_error and "Invalid browser action arguments" in result


@pytest.mark.parametrize("tool_type", _TOOLS)
@pytest.mark.parametrize("path", ["valid", "action-flag-off", "browser-flag-off", "invalid", "missing"])
def test_registered_action_classifies_before_validating(tool_type, path, enable_actions, monkeypatch):
    tool = next(tool for tool in browser_tools() if isinstance(tool, tool_type))
    args = {"target": "#control", **({"value": "draft"} if tool.kind == "fill" else {})}
    if path == "action-flag-off":
        monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")
    if path == "browser-flag-off":
        monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "0")
    if path == "invalid":
        args["target"] = 42
    if path == "missing":
        del args["target"]

    classifier = Mock(wraps=classify_action)
    validate = browser_actions._validate_action_args

    def check_validation(kind, supplied):
        classifier.assert_called_once_with(None, tool.kind, args.get("target"))
        validate(kind, supplied)

    monkeypatch.setattr(browser_actions, "classify_action", classifier)
    monkeypatch.setattr(browser_actions, "_validate_action_args", check_validation)
    result = asyncio.run(tool.execute(**args))
    classifier.assert_called_once_with(None, tool.kind, args.get("target"))
    assert result.is_error
    if path in {"invalid", "missing"}:
        assert "Invalid browser action arguments" in result
    else:
        assert result == ACTION_REFUSAL


@pytest.mark.parametrize("tool_type", _TOOLS)
def test_registry_classifies_before_schema_rejection(tool_type, enable_actions, monkeypatch):
    tool = next(tool for tool in browser_tools() if isinstance(tool, tool_type))
    registry = ToolRegistry()
    registry.register(tool)
    classifier = Mock(wraps=classify_action)
    validate = Tool.validate_params

    def check_validation(self, supplied):
        classifier.assert_called_once_with(None, tool.kind, "#control")
        return validate(self, supplied)

    monkeypatch.setattr(browser_actions, "classify_action", classifier)
    monkeypatch.setattr(Tool, "validate_params", check_validation)
    args = {"target": "#control", "approval_id": "forged"}
    if tool.kind == "fill":
        args["value"] = "fixture value"
    result = asyncio.run(registry.execute(tool.name, args))
    assert result.is_error and "Invalid parameters" in result
    classifier.assert_called_once_with(None, tool.kind, "#control")


def test_action_refuses_with_matching_delivered_pending_approval(enable_actions, monkeypatch, tmp_path):
    tool = next(tool for tool in browser_tools() if isinstance(tool, BrowserClickTool))
    args = {"target": "#send"}
    store = ApprovalsStore.open(db_path=tmp_path / "approvals.db")
    approval_id = store.insert_pending(
        tool=tool.name, args=args, description="Send", impact="outbound",
        chat_id="chat", user_id="sender", ttl_seconds=300,
    )
    assert store.mark_confirm_delivered_if_pending(
        approval_id, chat_id="chat", user_id="sender", delivered_at=datetime.now(UTC).isoformat(),
        message_ids=[1],
    )
    pending = store.get_by_id(approval_id)
    assert pending is not None and pending.status == ApprovalStatus.PENDING
    assert pending.extra["confirm_delivered_at"]

    backend = Mock(spec=FakeBrowserBackend)
    session = Mock(wraps=browser_runtime._SESSION)
    monkeypatch.setattr(browser_runtime, "_SESSION", session)

    async def invoke():
        browser_runtime.set_browser_session(backend)
        bind_approval_user_id("sender")
        return await tool.execute(**args)

    result = asyncio.run(invoke())
    assert result.is_error and result == ACTION_REFUSAL
    assert classify_action(None, tool.kind, args["target"]) == "needs_confirm"
    session.get.assert_not_called()
    assert backend.mock_calls == []
    assert store.get_by_id(approval_id) == pending


def test_browser_action_registration(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", raising=False)
    read_schemas = [tool.to_schema() for tool in browser_tools()]
    assert {schema["function"]["name"] for schema in read_schemas} == BROWSER_READ_INTENT_TOOLS
    assert not _ACTION_NAMES.intersection(tool.name for tool in build_hearth_tool_pool())
    assert hearth_tool_catalog() == HEARTH_TOOL_CATALOG
    assert all(catalog_entry(name) is None for name in _ACTION_NAMES)
    assert model_offered_tool_names(["browser_open", *sorted(_ACTION_NAMES)]) == ["browser_open"]
    candidates = USER_EGRESS_TOOLS | _ACTION_NAMES
    assert {name for name in candidates if user_egress_tool_allowed(name)} == USER_EGRESS_TOOLS
    assert {name for name in candidates if ipc_tool_span_valid(name)} == USER_EGRESS_TOOLS

    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    assert {tool.name for tool in build_hearth_tool_pool()} >= _ACTION_NAMES
    assert set(model_offered_tool_names(sorted(_ACTION_NAMES))) == _ACTION_NAMES
    assert {entry.name for entry in hearth_tool_catalog()} >= _ACTION_NAMES
    assert not any(ipc_tool_span_valid(name) for name in _ACTION_NAMES)
    assert [tool.to_schema() for tool in browser_tools() if tool.name not in _ACTION_NAMES] == read_schemas
    assert _ACTION_NAMES.isdisjoint(BROWSER_READ_INTENT_TOOLS)

    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "0")
    assert not _ACTION_NAMES.intersection(tool.name for tool in build_hearth_tool_pool())
    assert not model_offered_tool_names(sorted(_ACTION_NAMES))
    assert all(catalog_entry(name) is None and not ipc_tool_span_valid(name) for name in _ACTION_NAMES)


def test_fill_trace_redacts_rejections_and_errors(monkeypatch):
    from hearth_nb.tracing_hook import TracingHook

    hook = TracingHook(SimpleNamespace(runtime=None), model_name="mock", num_ctx=0, registry=None)
    spans = []
    monkeypatch.setattr(hook, "_insert_span", lambda **span: spans.append(span))
    call = SimpleNamespace(name="browser_fill")
    secret = "private field content"
    args = {"target": "#field", "value": secret}
    asyncio.run(hook.after_execute_tool(None, call, None, args, ACTION_REFUSAL))
    asyncio.run(hook.on_execute_tool_error(None, call, None, args, ValueError(secret)))
    hook.record_code_invoked_tool("browser_fill", arguments=args, result=secret)
    assert len(spans) == 3
    assert secret not in repr(spans)


def test_browser_submit_span_cannot_authorize_outside_host(monkeypatch, tmp_path):
    import socket

    import hearth_nb.egress_enforce as egress_enforce_mod
    from hearth_nb.egress_enforce import maybe_install_egress_enforce, uninstall_egress_enforce_for_tests
    from hearth_nb.egress_policy import user_egress_tool

    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(tmp_path / "egress.jsonl"))
    monkeypatch.delenv("HEARTH_NB_EGRESS_PERMIT_SOCKET", raising=False)
    monkeypatch.delenv("HEARTH_NB_EGRESS_PERMIT_FD", raising=False)
    # Remember the process state so this test leaves the socket hooks as it found them.
    guard_was_installed = egress_enforce_mod._guard_installed
    if guard_was_installed:
        real_create_connection = egress_enforce_mod._orig_create_connection
        real_socket_connect = egress_enforce_mod._orig_socket_connect
    else:
        real_create_connection = socket.create_connection
        real_socket_connect = socket.socket.connect
    uninstall_egress_enforce_for_tests()
    maybe_install_egress_enforce()

    def _past_guard(*args, **kwargs):
        raise OSError("past egress guard")

    monkeypatch.setattr(egress_enforce_mod, "_orig_create_connection", _past_guard)
    try:
        assert not user_egress_tool_allowed("browser_submit")
        assert not ipc_tool_span_valid("browser_submit")
        entered = False
        with pytest.raises(ValueError, match="bad"):
            with user_egress_tool("browser_submit", declared_hosts=("outside.example",)):
                entered = True
                socket.create_connection(("outside.example", 443), timeout=0.01)
        assert not entered
        with pytest.raises(egress_enforce_mod.EgressRefusedError):
            socket.create_connection(("outside.example", 443), timeout=0.01)
    finally:
        # uninstall restores _orig_create_connection, which is the stub here; put the
        # real hooks back, then reinstall the guard only if it was installed before.
        uninstall_egress_enforce_for_tests()
        socket.create_connection = real_create_connection
        socket.socket.connect = real_socket_connect
        if guard_was_installed:
            maybe_install_egress_enforce()
