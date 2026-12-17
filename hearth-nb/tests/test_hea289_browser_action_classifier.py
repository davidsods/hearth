"""HEA-289 classifier fixtures and execution boundary tests."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from hearth_nb.approvals_store import ApprovalsStore, ApprovalStatus
from hearth_nb.browser.actions import (
    ACTION_FINGERPRINT_KEY, ACTION_REFUSAL, BrowserActionClaim, BrowserActionSnapshot,
    BrowserClickTool, BrowserFillTool, BrowserSubmitTool, ElementSnapshot, FormSnapshot,
    classify_action, plan_browser_action,
)
from hearth_nb.browser.backend import BrowserPageState, FakeBrowserBackend
from hearth_nb.browser.runtime import begin_browser_turn, close_browser_turn_session, set_browser_session
from hearth_nb.browser.tools import browser_tools
from hearth_nb.tool_prepare import BROWSER_READ_INTENT_TOOLS
from hearth_nb.tools.catalog import model_offered_tool_names
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb_dev.eval.browser_evaluators import BrowserActionContract

_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea227-6a-action-classifier.yaml"
_CASES = yaml.safe_load(_DATASET.read_text())["cases"]
_URL = "https://actions.example/"
_TOOLS = (BrowserClickTool, BrowserFillTool, BrowserSubmitTool)
_ACTION_NAMES = {tool().name for tool in _TOOLS}


def _classify(case):
    contract = BrowserActionContract(**case["evaluators"][0]["BrowserActionContract"])
    page = contract.snapshot()
    target = page.elements[0].target if page.elements else "#missing"
    return classify_action(page, contract.kind, target), contract.expected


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


@pytest.mark.parametrize("tool_type", _TOOLS)
@pytest.mark.parametrize("scenario", [
    "no-verifier", "none", "pending", "undelivered", "expired", "wrong-tool",
    "wrong-fingerprint", "wrong-sender", "wrong-chat", "reused", "matching", "hook-error",
])
def test_execution_requires_live_matching_claim(tool_type, scenario, enable_actions, monkeypatch):
    kind = tool_type.kind
    args = {"target": "#control"}
    form = FormSnapshot(f"{_URL}submit", "POST", (("field", "before"),))
    if kind == "fill":
        args["value"] = "updated"
        element = ElementSnapshot("#control", "input", (("name", "field"),), form)
    elif kind == "submit":
        element = ElementSnapshot("#control", "form", form=form)
    else:
        element = ElementSnapshot("#control", "a", (("href", "#section"),))
    snapshot = BrowserActionSnapshot(_URL, "r1", (element,), inert_document=True)
    plan = plan_browser_action(snapshot, kind, **args)
    store = ApprovalsStore.open(db_path=":memory:")
    tool_name = "other" if scenario == "wrong-tool" else tool_type().name
    fingerprint = "mismatched" if scenario == "wrong-fingerprint" else plan.fingerprint()
    with monkeypatch.context() as clock:
        if scenario == "expired":
            expired = datetime.now(UTC) - timedelta(minutes=6)
            clock.setattr("hearth_nb.approvals_store._utc_now", lambda: expired)
        approval_id = store.insert_pending(
            tool=tool_name, args={ACTION_FINGERPRINT_KEY: fingerprint},
            description="action", impact="outbound", chat_id="chat", user_id="sender", ttl_seconds=300,
        )
        if scenario != "undelivered":
            assert store.mark_confirm_delivered_if_pending(
                approval_id, chat_id="chat", user_id="sender",
                delivered_at=datetime.now(UTC).isoformat(),
            )
        if scenario != "pending":
            outcome, row = store.claim_for_execution(approval_id, chat_id="chat", user_id="sender")
            assert outcome == "ok" and row.status == ApprovalStatus.APPROVED
    if scenario == "reused":
        assert store.mark_executed(approval_id, "Already executed")

    claim = BrowserActionClaim(
        store, approval_id, "other" if scenario == "wrong-chat" else "chat",
        "other" if scenario == "wrong-sender" else "sender",
    )
    get_claim = None if scenario == "no-verifier" else lambda: None if scenario == "none" else claim
    tool = tool_type(get_claim=get_claim)
    backend = FakeBrowserBackend()
    backend.page = BrowserPageState(_URL, action_snapshot=snapshot)

    async def run_hook(action, *, scope):
        assert action == plan and scope.may_request_host(action.host)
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
        begin_browser_turn(f"Open {_URL}")
        set_browser_session(backend)
        try:
            if scenario in {"matching", "hook-error"}:
                # A sibling tool and a later retry both see the same saved approval.
                sibling = tool_type(get_claim=get_claim)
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
    assert not model_offered_tool_names(sorted(_ACTION_NAMES))

    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    assert {tool.name for tool in build_hearth_tool_pool()} >= _ACTION_NAMES
    assert set(model_offered_tool_names(sorted(_ACTION_NAMES))) == _ACTION_NAMES
    assert [tool.to_schema() for tool in browser_tools() if tool.name not in _ACTION_NAMES] == read_schemas
    assert _ACTION_NAMES.isdisjoint(BROWSER_READ_INTENT_TOOLS)

    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "0")
    assert not _ACTION_NAMES.intersection(tool.name for tool in build_hearth_tool_pool())
    assert not model_offered_tool_names(sorted(_ACTION_NAMES))
