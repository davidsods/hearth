"""Browser plans use the delivered, persisted ApprovalGate end to end."""

import asyncio
import json
import socket
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI

from hearth_nb import app, approvals_store, tracing
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore, approvable_tool_names
from hearth_nb.approvals_store import ApprovalStatus
from hearth_nb.browser.action_fixture import ActionFixtureBackend, action_fixture_snapshot
from hearth_nb.browser.actions import BrowserFillTool, BrowserSubmitTool
from hearth_nb.browser.backend import set_browser_backend_for_tests
from hearth_nb.browser.runtime import set_browser_session
from hearth_nb.browser.tools import browser_tools
from hearth_nb.egress_policy import user_egress_tool_allowed
from hearth_nb.egress_proxy_policy import ipc_tool_span_valid
from hearth_nb.flags import BROWSER_ACTION_TOOLS
from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
from hearth_nb.tools.catalog import hearth_tool_catalog
from hearth_nb.tools.gated import ApprovalGatedTool, dispatch_approval_reply

_CHAT = "browser-chat"
_SENTINEL = "BrowserFillOnlyInDeliveredConfirm8904"
_TARGET = "#apply"
_DESTINATION = "https://destination.example/receive"


@pytest.fixture
def enable(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", "0")


def _fixture(kind="submit"):
    snapshot = action_fixture_snapshot({
        "target": _TARGET, "tag": "input" if kind == "fill" else "form",
        "attrs": [["name", "message"]],
        "form": {"action_url": _DESTINATION, "method": "POST", "fields": [["message", "draft"]]},
    }, inert_document=False)
    return ActionFixtureBackend(snapshot)


def _gate(tmp_path):
    memory = PendingApprovalStore(tmp_path / "hearth.db")
    return ApprovalGate(memory), memory.organize_store


async def _request(gate, backend, *, value=None):
    set_browser_session(backend)
    args = {"target": _TARGET}
    tool = BrowserSubmitTool()
    if value is not None:
        tool = BrowserFillTool()
        args["value"] = value
    result = await ApprovalGatedTool(tool, gate=gate, chat_id=_CHAT).execute(**args)
    assert "APPROVAL_REQUIRED" in result
    pending = gate.get_pending(_CHAT)
    assert pending is not None
    return pending, result


def _deliver(gate, pending):
    mark_confirm_delivered_after_send(gate, _CHAT, pending.action_id, sent_text=pending.payload["confirm_prompt"])


async def _reply(gate, text="yes", *, user=_CHAT, chat=_CHAT):
    return await dispatch_approval_reply(gate.handle_user_reply, chat, text, user_id=user)


def test_undelivered_confirm_and_buttons_alone_cannot_submit(enable, tmp_path):
    gate, store = _gate(tmp_path)
    backend = _fixture()

    async def flow():
        pending, _ = await _request(gate, backend)
        mark_confirm_delivered_after_send(
            gate, _CHAT, pending.action_id, sent_text="No confirm text here",
            buttons=[[f"yes:{pending.action_id}"], [f"no:{pending.action_id}"]],
        )
        assert await _reply(gate) == pending.payload["confirm_prompt"]
        assert store.claim_for_execution(pending.action_id, chat_id=_CHAT, user_id=_CHAT)[0] != "ok"
        assert backend.actions == []

    asyncio.run(flow())


def test_expired_delivered_submit_is_refused(enable, tmp_path, monkeypatch):
    gate, store = _gate(tmp_path)
    backend = _fixture()
    now = datetime.now(UTC)
    monkeypatch.setattr(approvals_store, "_utc_now", lambda: now)

    async def flow():
        nonlocal now
        pending, _ = await _request(gate, backend)
        _deliver(gate, pending)
        now += timedelta(minutes=5, seconds=1)
        assert "expired" in await _reply(gate)
        assert store.get_by_id(pending.action_id).status == ApprovalStatus.EXPIRED
        assert backend.actions == []

    asyncio.run(flow())


@pytest.mark.parametrize("persisted", ["0", "1"])
def test_delivered_submit_claim_records_one_outcome_and_refuses_replay(enable, tmp_path, monkeypatch, persisted):
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", persisted)
    gate, store = _gate(tmp_path)
    backend = _fixture()

    async def flow():
        pending, _ = await _request(gate, backend)
        assert all(s in pending.payload["confirm_prompt"] for s in (_DESTINATION, "POST", _TARGET, "message", "draft"))
        _deliver(gate, pending)
        first, second = await asyncio.gather(_reply(gate), _reply(gate, f"yes:{pending.action_id}"))
        assert "completed" in first or "completed" in second
        replay = await _reply(gate, f"yes:{pending.action_id}")
        assert "already been used" in replay or "does not match a pending approval" in replay
        assert store.claim_for_execution(pending.action_id, chat_id=_CHAT, user_id=_CHAT)[0] == "replay"
        assert backend.actions == [("submit", {"target": _TARGET}, backend.snapshot)]
        row = store.get_by_id(pending.action_id)
        assert row.status == ApprovalStatus.EXECUTED
        assert row.outcome_message == "Browser action completed."

    asyncio.run(flow())


def test_edit_restarts_confirm_and_only_new_value_can_run(enable, tmp_path):
    gate, store = _gate(tmp_path)
    backend = _fixture("fill")

    async def flow():
        old, _ = await _request(gate, backend, value="old value")
        _deliver(gate, old)
        assert await _reply(gate, "Change the field value.") is None
        new, _ = await _request(gate, backend, value="new value")
        assert new.action_id != old.action_id
        assert store.get_by_id(old.action_id).status == ApprovalStatus.DENIED
        assert "new value" in new.payload["confirm_prompt"] and "old value" not in new.payload["confirm_prompt"]
        await _reply(gate, f"yes:{old.action_id}")
        await _reply(gate)
        assert backend.actions == []
        _deliver(gate, new)
        await _reply(gate)
        assert backend.actions == [("fill", {"target": _TARGET, "value": "new value"}, backend.snapshot)]

    asyncio.run(flow())


@pytest.mark.parametrize(("chat", "user"), [(_CHAT, "other-sender"), ("other-chat", _CHAT)])
def test_approval_is_bound_to_chat_and_sender(enable, tmp_path, chat, user):
    gate, store = _gate(tmp_path)
    backend = _fixture()

    async def flow():
        pending, _ = await _request(gate, backend)
        _deliver(gate, pending)
        await _reply(gate, chat=chat, user=user)
        await _reply(gate, f"yes:{pending.action_id}", chat=chat, user=user)
        assert backend.actions == []
        assert store.get_by_id(pending.action_id).status == ApprovalStatus.PENDING

    asyncio.run(flow())


@pytest.mark.parametrize("change", ["url", "host", "revision", "document_id", "target", "form", "method", "fields"])
def test_changed_live_action_is_refused_after_claim(enable, tmp_path, change):
    gate, store = _gate(tmp_path)
    backend = _fixture()

    async def flow():
        pending, _ = await _request(gate, backend)
        _deliver(gate, pending)
        snapshot = backend.snapshot
        target = snapshot.elements[0]
        if change in {"url", "host", "revision", "document_id"}:
            changes = {"url": {"url": snapshot.url + "other"}, "host": {"url": "https://different.example/"},
                       "revision": {"revision": "updated"}, "document_id": {"document_id": "replacement"}}
            backend.snapshot = replace(snapshot, **changes[change])
        elif change == "target":
            backend.snapshot = replace(snapshot, elements=(replace(target, target="#moved"),))
        else:
            changes = {"form": {"action_url": _DESTINATION + "/new"}, "method": {"method": "GET"},
                       "fields": {"fields": (("message", "changed"),)}}
            backend.snapshot = replace(snapshot, elements=(replace(target, form=replace(target.form, **changes[change])),))
        outcome = await _reply(gate)
        assert "refused" in outcome
        assert backend.actions == []
        assert store.get_by_id(pending.action_id).outcome_message == outcome

    asyncio.run(flow())


def test_read_click_runs_without_approval(enable, tmp_path):
    from hearth_nb.browser.actions import BrowserClickTool

    gate, _ = _gate(tmp_path)
    backend = ActionFixtureBackend(action_fixture_snapshot({
        "tag": "a", "target": "#link", "attrs": [["href", "#detail"]],
    }, inert_document=True))

    async def flow():
        set_browser_session(backend)
        tool = ApprovalGatedTool(BrowserClickTool(), gate=gate, chat_id=_CHAT)
        assert not (await tool.execute(target="#link")).is_error
        assert gate.get_pending(_CHAT) is None
        assert len(backend.actions) == 1

    asyncio.run(flow())


@pytest.mark.parametrize("disabled", ["HEARTH_NB_BROWSER_ENABLED", "HEARTH_NB_BROWSER_ACTIONS_ENABLED"])
def test_flag_off_isolation(enable, monkeypatch, disabled, tmp_path):
    from hearth_nb.prompts.loader import compose_hearth_system_prompt
    from hearth_nb.turn.trace_scope import trace_chat_turn

    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    settings = app.load_settings()

    def surface():
        schemas = [t.to_schema() for t in browser_tools()]
        catalog = hearth_tool_catalog()
        names = [entry.name for entry in catalog]
        ctx = SimpleNamespace(settings=settings, chat_id=_CHAT, trace_channel="test",
                              user_text="Original browser turn", registry=SimpleNamespace(tool_names={"browser_fill"}))
        with trace_chat_turn(ctx) as trace:
            trace.final_reply = "Original browser reply"
            row = trace.to_row()
            trace_text = (row["user_message"], row["final_reply"])
        return (catalog, schemas, compose_hearth_system_prompt(settings, offered_tool_names=names),
                approvable_tool_names(), [user_egress_tool_allowed(n) for n in BROWSER_ACTION_TOOLS],
                [ipc_tool_span_valid(n) for n in BROWSER_ACTION_TOOLS], trace_text)

    monkeypatch.setenv(disabled, "0")
    actual = surface()
    monkeypatch.delenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED")
    assert actual == surface()
    assert BROWSER_ACTION_TOOLS.isdisjoint(actual[3])
    assert not any(actual[4] + actual[5])
    assert actual[6] == ("Original browser turn", "Original browser reply")
    assert not any(schema["function"]["name"] in BROWSER_ACTION_TOOLS for schema in actual[1])


def test_claimed_execution_only_authorizes_bound_destination(enable, tmp_path, monkeypatch):
    from hearth_nb import egress_enforce, egress_proxy, egress_proxy_client

    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(tmp_path / "egress.jsonl"))
    monkeypatch.setattr(egress_enforce, "_proxy_ipc_enabled", lambda: True)
    monkeypatch.setattr(egress_proxy_client, "_send", lambda msg: egress_proxy._handle_permit_request(
        msg, authenticated=True,
    )["ok"])
    monkeypatch.setattr(egress_proxy, "_registry", egress_proxy.PermitRegistry())
    monkeypatch.setattr(egress_enforce, "_resolve_host_ips", lambda host: frozenset())
    gate, _ = _gate(tmp_path)
    backend = _fixture()
    perform = backend.perform_action

    async def checked(*args):
        assert user_egress_tool_allowed("browser_submit")
        assert socket.create_connection(("destination.example", 443)) == "past guard"
        with pytest.raises(egress_enforce.EgressRefusedError):
            socket.create_connection(("unrelated.example", 443))
        assert egress_proxy.proxy_destination_allowed("destination.example", 443)
        assert not egress_proxy.proxy_destination_allowed("unrelated.example", 443)
        return await perform(*args)

    monkeypatch.setattr(backend, "perform_action", checked)

    async def flow():
        assert not egress_proxy._get_registry().open_tool("fake", "browser_submit", ["destination.example"])
        pending, _ = await _request(gate, backend)
        assert not egress_proxy.proxy_destination_allowed("destination.example", 443)
        _deliver(gate, pending)
        assert "completed" in await _reply(gate)
        assert backend.actions
        assert not egress_proxy.proxy_destination_allowed("destination.example", 443)

    egress_enforce.uninstall_egress_enforce_for_tests()
    egress_enforce.maybe_install_egress_enforce()
    try:
        with monkeypatch.context() as guard:
            guard.setattr(egress_enforce, "_orig_create_connection", lambda *_args, **_kwargs: "past guard")
            asyncio.run(flow())
    finally:
        egress_enforce.uninstall_egress_enforce_for_tests()


def test_full_fill_request_delivery_yes_and_trace_db_wal_redaction(enable, tmp_path, monkeypatch):
    from hearth_nb.tool_prepare import BROWSER_READ_INTENT_TOOLS
    from hearth_nb.tracing_hook import TracingHook
    from hearth_nb.turn_policy import TurnRoute

    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("HEARTH_TRACING", "1")
    monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
    monkeypatch.setattr(TracingHook, "wants_streaming", lambda self: True)
    backend = _fixture("fill")
    gate, store = _gate(tmp_path)
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        index = len(requests)
        if index < 3:
            name, arguments = ("browser_open", {"url": backend.snapshot.url}) if index == 1 else (
                "browser_fill", {"target": _TARGET, "value": _SENTINEL})
            message = {"tool_calls": [{"index": 0, "id": str(index), "type": "function",
                                       "function": {"name": name, "arguments": json.dumps(arguments)}}]}
        else:
            message = {"content": f"The value {_SENTINEL} is waiting for approval."}
        packet = {"id": "mock", "created": 0, "model": "llama3.2",
                  "choices": [{"index": 0, "delta": message, "finish_reason": "tool_calls" if index < 3 else "stop"}]}
        return httpx.Response(200, text=f"data: {json.dumps(packet)}\n\ndata: [DONE]\n\n",
                              headers={"content-type": "text/event-stream"})

    def client(**kwargs):
        kwargs["http_client"] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        return AsyncOpenAI(**kwargs)

    monkeypatch.setattr("nanobot.providers.openai_compat_provider.AsyncOpenAI", client)
    settings = app.load_settings()
    runtime = tracing.get_tracing(settings)
    assert runtime is not None

    async def flow():
        reply = await app.chat(
            f"Open {backend.snapshot.url} in the browser and fill the field with {_SENTINEL}.",
            settings=settings, approval_gate=gate, chat_id=_CHAT, trace_channel="telegram",
            turn_route=TurnRoute(tool_allowlist=BROWSER_READ_INTENT_TOOLS | BROWSER_ACTION_TOOLS),
        )
        pending = gate.get_pending(_CHAT)
        assert pending is not None
        from hearth_nb.approval_prompt import deliver_pending_gate_confirm

        prompt = deliver_pending_gate_confirm(gate, _CHAT, reply)
        assert _SENTINEL in pending.payload["confirm_prompt"] and pending.payload["confirm_prompt"] in prompt
        assert backend.actions == []
        mark_confirm_delivered_after_send(gate, _CHAT, pending.action_id, sent_text=prompt)
        assert "completed" in await _reply(gate)
        assert store.get_by_id(pending.action_id).status == ApprovalStatus.EXECUTED
        assert backend.actions[0][1]["value"] == _SENTINEL
        assert len(requests) == 3
        tool_results = [msg for req in requests for msg in req["messages"] if msg["role"] == "tool"]
        assert any("APPROVAL_REQUIRED" in msg["content"] for msg in tool_results)
        assert _SENTINEL not in repr(tool_results)

    set_browser_backend_for_tests(backend)
    try:
        with closing(runtime.store):
            asyncio.run(flow())
            assert runtime.store.recent_turns()
            for path in (runtime.db_path, runtime.db_path.with_suffix(".db-wal")):
                assert _SENTINEL.encode() not in path.read_bytes()
    finally:
        set_browser_backend_for_tests(None)
