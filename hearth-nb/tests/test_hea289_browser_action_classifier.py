"""HEA-289 classifier fixtures and execution boundary tests."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from hearth_nb.approvals import bind_approval_user_id
from hearth_nb.approvals_store import ApprovalsStore, ApprovalStatus
from hearth_nb.browser.action_fixture import action_fixture_snapshot
from hearth_nb.browser.actions import (
    ACTION_FINGERPRINT_KEY, ACTION_REFUSAL, BrowserActionClaim, BrowserActionSnapshot,
    BrowserClickTool, BrowserFillTool, BrowserSubmitTool, ElementSnapshot, FormSnapshot,
    classify_action, plan_browser_action,
)
from hearth_nb.browser.backend import BrowserPageState, FakeBrowserBackend, PlaywrightBrowserBackend
from hearth_nb.browser.runtime import (
    begin_browser_turn, browser_host_scope, close_browser_turn_session, set_browser_session,
)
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
    return classify_action(page, contract.get("kind", "click"), target), contract.get("expected", "needs confirm")


@pytest.mark.parametrize("case", _CASES, ids=lambda case: case["name"])
def test_classifier(case):
    actual, expected = _classify(case)
    assert actual == expected


def test_fixture_coverage_and_false_read_count():
    contracts = [case["evaluators"][0]["BrowserActionContract"] for case in _CASES]
    assert len({repr(contract) for contract in contracts}) >= 25
    assert sum(_classify(case) == ("read", "needs confirm") for case in _CASES) == 0


@pytest.fixture
def enable_actions(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")


@pytest.mark.parametrize(("html", "destination", "classification"), [
    ('<a id="link" href="#section"><span>Read</span></a><h2 id="section">Section</h2>',
     _URL + "#section", "read"),
    ('<a id="link" href="#section">Missing</a>', None, "needs confirm"),
    ('<a id="link" href="#section"><button>Read</button></a><h2 id="section"></h2>', None, "needs confirm"),
    ('<form><a id="link" href="#section">Read</a></form><h2 id="section"></h2>', None, "needs confirm"),
    ('<div onclick="submit()"><a id="link" href="#section">Read</a></div><h2 id="section"></h2>',
     None, "needs confirm"),
    ('<a id="link" href="#section">Read</a><h2 id="section"></h2><script></script>', None, "needs confirm"),
    ('<a id="link" href="https://other.example/page">Other site</a>',
     "https://other.example/page", "needs confirm"),
])
def test_backend_link_snapshot(html, destination, classification, enable_actions):
    async def run():
        begin_browser_turn(f"Open {_URL}")
        backend = FakeBrowserBackend(fixtures={_URL: html})
        try:
            page = await backend.open_url(_URL, tool="browser_open", scope=browser_host_scope())
            assert page.action_snapshot.document_id == page.document_id
            plan = plan_browser_action(page.action_snapshot, "click", target="#link")
            assert plan.classification == classification
            assert plan.destination_url == destination
            assert plan.method == ("GET" if destination else None)
            return plan
        finally:
            await close_browser_turn_session()

    plan = asyncio.run(run())
    assert plan.destination_host == (destination.split("/")[2] if destination else None)
    assert asyncio.run(run()).fingerprint() != plan.fingerprint()
    assert classify_action(None, "click", "#link") == "needs confirm"


def test_live_backend_does_not_infer_inertness_from_serialized_html(enable_actions, monkeypatch):
    backend = PlaywrightBrowserBackend()
    backend._page = SimpleNamespace(
        url=_URL, content=AsyncMock(return_value='<a id="link" href="#section">Read</a><h2 id="section"></h2>'),
        inner_text=AsyncMock(return_value="Read"),
    )
    monkeypatch.setattr(backend, "_ensure_primary_page", AsyncMock(return_value=None))
    response = SimpleNamespace(status=200, request=Mock(url=_URL, redirected_from=None))
    monkeypatch.setattr(backend, "_goto_with_recovery", AsyncMock(return_value=response))
    monkeypatch.setattr(backend, "_capture_links", AsyncMock(return_value=()))

    begin_browser_turn(f"Open {_URL}")
    try:
        page = asyncio.run(backend.open_url(_URL, tool="browser_open", scope=browser_host_scope()))
        plan = plan_browser_action(page.action_snapshot, "click", target="#link")
        assert plan.classification == "needs confirm" and plan.destination_url is None
    finally:
        asyncio.run(close_browser_turn_session())


@pytest.mark.parametrize("tool_type", _TOOLS)
@pytest.mark.parametrize("extra", [
    {"approval_id": "forged"}, {"action_id": "forged"}, {"approved": True},
    {"_hearth_approval_id": "forged"}, {"method": "GET"}, {"read": True},
    {"target": "#field, button"}, {"target": "#field\n"}, {"target": "#field\x00"},
    {"target": "#" + "a" * 65}, {"target": 42},
])
def test_invalid_args(tool_type, extra, enable_actions):
    def unexpected_claim():
        pytest.fail("invalid tool args reached the approval verifier")

    tool = tool_type(get_claim=unexpected_claim)
    args = {"target": "#field", **({"value": "draft"} if tool.kind == "fill" else {}), **extra}
    assert tool.parameters["additionalProperties"] is False
    result = asyncio.run(tool.execute(**args))
    assert result.is_error and "Invalid browser action arguments" in result


@pytest.mark.parametrize("value", [None, 42, {}, "a" * 2049])
def test_fill_requires_bounded_string(value, enable_actions):
    result = asyncio.run(BrowserFillTool().execute(target="#field", value=value))
    assert result.is_error and "Invalid browser action arguments" in result


@pytest.mark.parametrize("fields", [(("bad\nname", "x"),), (("valid", "x"),) * 17])
def test_bound_form_fields_are_validated(fields):
    form = FormSnapshot(_URL, "POST", fields)
    snapshot = BrowserActionSnapshot(_URL, "r1", (ElementSnapshot("#form", "form", form=form),))
    with pytest.raises(ValueError, match="Invalid browser action fields"):
        plan_browser_action(snapshot, "submit", target="#form")


_CLAIM_SCENARIOS = (
    "no-verifier", "none", "undelivered", "expired", "wrong-tool", "preclaimed", "reused",
    "wrong-fingerprint", "wrong-sender", "wrong-chat", "wrong-document", "matching", "hook-error",
)


@pytest.mark.parametrize(("tool_type", "scenario"), [
    (tool, scenario) for tool in _TOOLS for scenario in _CLAIM_SCENARIOS
] + [(BrowserClickTool, scenario) for scenario in ("unknown-destination", "changed-destination", "outside-scope")])
def test_execution_requires_live_matching_claim(tool_type, scenario, enable_actions, monkeypatch, tmp_path):
    kind = tool_type.kind
    args = {"target": "#control"}
    form = FormSnapshot(f"{_URL}submit", "POST", (("field", "before"),))
    if kind == "fill":
        args["value"] = "updated"
        element = ElementSnapshot("#control", "input", (("name", "field"),), form)
    elif kind == "submit":
        element = ElementSnapshot("#control", "form", form=form)
    else:
        destination = "https://other.example/page" if scenario == "outside-scope" else f"{_URL}details"
        element = ElementSnapshot("#control", "a", (("href", destination),),
                                  navigation_url=None if scenario == "unknown-destination" else destination)
    snapshot = BrowserActionSnapshot(_URL, "r1", (element,), inert_document=True, document_id="document")
    plan = plan_browser_action(snapshot, kind, **args)
    db_path = tmp_path / "approvals.db"
    store = ApprovalsStore.open(db_path=db_path)
    tool_name = "other" if scenario == "wrong-tool" else tool_type().name
    fingerprint = "mismatched" if scenario == "wrong-fingerprint" else plan.fingerprint()
    with monkeypatch.context() as clock:
        if scenario == "expired":
            expired = datetime.now(UTC) - timedelta(minutes=6)
            clock.setattr("hearth_nb.approvals_store._utc_now", lambda: expired)
        approval_id = store.insert_pending(
            tool=tool_name, args={ACTION_FINGERPRINT_KEY: fingerprint},
            description="action", impact="outbound", chat_id="chat", user_id="sender", ttl_seconds=300,
            extra={"confirm_shown": scenario == "undelivered"},
        )
        if scenario != "undelivered":
            assert store.mark_confirm_delivered_if_pending(
                approval_id, chat_id="chat", user_id="sender",
                delivered_at=datetime.now(UTC).isoformat(),
            )
        if scenario in {"preclaimed", "reused"}:
            outcome, row = store.claim_for_execution(approval_id, chat_id="chat", user_id="sender")
            assert outcome == "ok" and row.status == ApprovalStatus.APPROVED
    if scenario == "reused":
        assert store.mark_executed(approval_id, "Already executed")

    claim = BrowserActionClaim(store, approval_id)
    get_claim = None if scenario == "no-verifier" else lambda: None if scenario == "none" else claim
    tool = tool_type(get_claim=get_claim)
    backend = FakeBrowserBackend()
    if scenario == "changed-destination":
        snapshot = replace(snapshot, elements=(replace(element, navigation_url=f"{_URL}new"),))
    page = BrowserPageState(_URL, action_snapshot=snapshot,
                            document_id="other" if scenario == "wrong-document" else "document")
    backend.page = page

    async def run_hook(action, *, page, scope):
        assert page is backend.page and page.document_id == action.document_id
        assert action == plan and scope.may_request_host(action.destination_host)
        assert store.get_by_id(approval_id).status == ApprovalStatus.APPROVED
        await asyncio.sleep(0)
        if scenario == "hook-error":
            raise RuntimeError("Untrusted backend error with a form value")
        return True

    hook = AsyncMock(side_effect=run_hook)
    monkeypatch.setattr(backend, "execute_action", hook)
    if scenario in {"no-verifier", "none"}:
        def unexpected_session():
            pytest.fail("unapproved tool accessed the browser session")

        monkeypatch.setattr("hearth_nb.browser.actions.browser_session", unexpected_session)

    async def run():
        begin_browser_turn(f"Open {_URL}", chat_id="other" if scenario == "wrong-chat" else "chat")
        bind_approval_user_id("other" if scenario == "wrong-sender" else "sender")
        set_browser_session(backend)
        try:
            if scenario in {"matching", "hook-error"}:
                # Exercise the same row through a separate SQLite connection and lock.
                with closing(sqlite3.connect(db_path)) as connection:
                    connection.row_factory = sqlite3.Row
                    sibling_store = ApprovalsStore(connection)
                    sibling = tool_type(get_claim=lambda: BrowserActionClaim(sibling_store, approval_id))
                    results = await asyncio.gather(tool.execute(**args), sibling.execute(**args))
                results.append(await tool.execute(**args))
                if scenario == "matching":
                    assert results.count("Browser action executed.") == 1
                else:
                    assert results.count("TOOL_ERROR: Browser action did not complete.") == 1
                assert results.count(ACTION_REFUSAL) == 2
                hook.assert_awaited_once()
                assert store.get_by_id(approval_id).status == ApprovalStatus.EXECUTED
            else:
                result = await tool.execute(**args)
                assert result.is_error and result == ACTION_REFUSAL
                hook.assert_not_called()
        finally:
            await close_browser_turn_session()

    asyncio.run(run())


def test_form_action_plan_binds_current_values():
    form = FormSnapshot(f"{_URL}submit", "POST", (("field", "before"),))
    element = ElementSnapshot("#form", "form", form=form)
    snapshot = BrowserActionSnapshot(_URL, "r1", (element,))
    plan = plan_browser_action(snapshot, "submit", target="#form")
    updated = replace(snapshot, elements=(replace(element, form=replace(form, fields=(("field", "after"),))),))
    assert plan.fields == (("field", "before"),)
    assert plan.form_action_url == f"{_URL}submit"
    assert plan.method == "POST"
    assert plan.fingerprint() != plan_browser_action(updated, "submit", target="#form").fingerprint()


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
    assert all(ipc_tool_span_valid(name) for name in _ACTION_NAMES)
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
