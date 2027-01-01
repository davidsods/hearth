"""nb engine hook for the shared eval harness (live Ollama via hearth_nb.app.chat).

The harness grades ``HearthEvalOutput``. ``chat()`` records tools on the hearth_nb
trace store and returns only the reply text, so this module copies that trace into
the output (including its trace id). It points nb SQLite prefs at the eval throwaway
DB, then delegates the turn to ``chat()`` (deterministic preference save, etc.).
Hermetic fixtures are read from the daemon eval stubs.
An inbound document goes through ``deliver_inbound_document_turn``, as on Telegram.
nb search/fetch in this turn never call the network: a URL with no fixture
returns a tool error, and non-loopback ``socket.connect`` is refused.
"""

from __future__ import annotations

import asyncio
import dataclasses
import ipaddress
import os
import socket
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hearth_nb_dev.eval.file_search_env import enable_eval_file_search
from hearth_nb_dev.eval.quiet_hours_fixture import use_quiet_hours_eval_fixture
from hearth_nb_dev.eval.research_fixture import use_research_eval_fixture
from hearth_nb_dev.eval.event_triggers_fixture import use_event_triggers_eval_fixture
from hearth_nb_dev.eval.page_save_fixture import use_page_save_eval_fixture
from hearth_nb_dev.eval.meeting_notes_fixture import use_meeting_notes_eval_fixture
from hearth_nb_dev.eval.saved_articles_fixture import use_saved_articles_eval_fixture
from hearth_nb_dev.eval.pdf_toolkit_fixture import use_pdf_toolkit_eval_fixture
from hearth_nb_dev.eval.bills_ledger_fixture import use_bills_ledger_eval_fixture
from hearth_nb_dev.eval.upkeep_log_fixture import use_upkeep_log_eval_fixture
from hearth_nb_dev.eval.receipt_vault_fixture import use_receipt_vault_eval_fixture
from hearth_nb_dev.eval.clipboard_fixture import use_clipboard_eval_fixture
from hearth_nb_dev.eval.mail_questions_fixture import use_mail_questions_eval_fixture
from hearth_nb_dev.eval.newsletters_fixture import use_newsletters_eval_fixture
from hearth_nb_dev.eval.relationship_context_fixture import use_relationship_context_eval_fixture
from hearth_nb_dev.eval.data_export_fixture import use_data_export_eval_fixture
from hearth_nb_dev.eval.image_toolkit_fixture import use_image_toolkit_eval_fixture
from hearth_nb_dev.eval.sheet_analysis_fixture import use_sheet_analysis_eval_fixture
from hearth_nb_dev.eval.nudges_fixture import use_nudges_eval_fixture
from hearth_nb_dev.eval.opportunities_fixture import use_opportunities_eval_fixture
from hearth_nb_dev.eval.plain_watch_fixture import use_plain_watch_eval_fixture
from hearth_nb_dev.eval.routine_manager_fixture import use_routine_manager_eval_fixture
from hearth_nb_dev.eval.mac_checks_fixture import use_mac_checks_eval_fixture
from hearth_nb_dev.eval.routine_offers_fixture import use_routine_offers_eval_fixture
from hearth_nb_dev.eval.starter_routines_fixture import use_starter_routines_eval_fixture
from hearth_nb_dev.eval.scheduled_tasks_fixture import use_scheduled_tasks_eval_fixture
from hearth_nb_dev.eval.unattended_read_fixture import use_unattended_read_eval_fixture

if TYPE_CHECKING:
    from hearth_daemon.eval.models import HearthEvalOutput
    from hearth_daemon.eval.runner import EvalRuntime
    from hearth_nb.progress import MacChatProgress
    from hearth_nb.web_search_runtime import HttpsFetchResult

_FETCH_FAILURE_MARKERS = ("tool_error", "could not fetch", "couldn't fetch", "couldn’t fetch")
_NO_FIXTURE_FETCH = (
    "TOOL_ERROR: Could not fetch page (hermetic eval has no fixture for this URL). "
    "Do not invent content."
)
_NO_FIXTURE_SEARCH = (
    "TOOL_ERROR: Web search is hermetic in eval and this case has no search fixture."
)


class _OutputWithToolTrace(dict[str, Any]):
    tool_calls: list[dict[str, Any]] | None
    runtime_route: dict[str, Any] | None


def install_tool_trace_output_hook() -> None:
    """Carry the trace through the shared runner without adding it to the output fields."""
    from hearth_daemon.eval import runner

    if getattr(runner, "_hearth_nb_tool_trace_output", False):
        return
    original = runner.output_to_dict

    def output_to_dict(out: HearthEvalOutput) -> dict[str, Any]:
        raw = original(out)
        if not hasattr(out, "tool_calls"):
            return raw
        with_trace = _OutputWithToolTrace(raw)
        with_trace.tool_calls = out.tool_calls
        with_trace.runtime_route = getattr(out, "runtime_route", None)
        return with_trace

    runner.output_to_dict = output_to_dict
    runner._hearth_nb_tool_trace_output = True


def _host_is_loopback(host: str) -> bool:
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@contextmanager
def block_non_loopback_connects():
    """Refuse a public socket. Loopback (local Ollama) stays open."""
    original = socket.socket

    class _GuardedSocket(original):  # type: ignore[misc, valid-type]
        def connect(self, address: Any) -> None:
            _refuse_public(address)
            super().connect(address)

        def connect_ex(self, address: Any) -> int:
            _refuse_public(address)
            return super().connect_ex(address)

    socket.socket = _GuardedSocket  # type: ignore[misc]
    try:
        yield
    finally:
        socket.socket = original  # type: ignore[misc]


def _refuse_public(address: Any) -> None:
    if isinstance(address, tuple) and address:
        host = address[0]
        if isinstance(host, str) and not _host_is_loopback(host):
            raise OSError(f"nb eval blocked non-loopback connect to {host}")


def _seed_meeting_prep_eval_notebook(data_dir: Path, meta: Mapping[str, Any]) -> None:
    notes = meta.get("meeting_prep_eval_notes")
    people = meta.get("meeting_prep_eval_people")
    if not notes and not people:
        return
    from hearth_nb.meeting_prep import seed_meeting_prep_eval_fixtures

    seed_meeting_prep_eval_fixtures(
        data_dir=data_dir,
        notes=[str(note) for note in notes] if isinstance(notes, list) else None,
        people=[row for row in people if isinstance(row, dict)] if isinstance(people, list) else None,
    )


@contextmanager
def _local_file_fixtures(meta):
    """Fixtures that work on local files, as one ``with`` item: Python allows 20 nested blocks, and the runner is at the limit."""
    with (
        use_sheet_analysis_eval_fixture(meta) as sheets, use_pdf_toolkit_eval_fixture(meta) as pdfs,
        use_meeting_notes_eval_fixture(meta) as meetings, use_saved_articles_eval_fixture(meta) as articles,
        use_image_toolkit_eval_fixture(meta) as pictures, use_data_export_eval_fixture(meta) as export,
        use_bills_ledger_eval_fixture(meta) as bills, use_upkeep_log_eval_fixture(meta) as upkeep,
        use_receipt_vault_eval_fixture(meta) as receipts, use_clipboard_eval_fixture(meta) as clipboard,
        use_relationship_context_eval_fixture(meta) as relationships, use_newsletters_eval_fixture(meta) as newsletters,
        use_mail_questions_eval_fixture(meta) as mail_questions,
    ):

        async def replay(settings, gate, chat_id):
            for one in filter(None, (sheets, pdfs, meetings, articles, pictures, export, bills, upkeep, receipts, clipboard, relationships, newsletters, mail_questions)):
                await one(settings, gate, chat_id)

        yield replay


@contextmanager
def _eval_preferences(data_dir: Path, preferences: Mapping[str, str]) -> Iterator[None]:
    """Expose synthetic facts for this turn in the shared eval database."""
    if not preferences:
        yield
        return
    from hearth_nb.document_memory import hearth_db_store

    store = hearth_db_store(data_dir)
    previous = {key: store.get_preference(key) for key in preferences}
    try:
        for key, value in preferences.items():
            store.set_preference(key, value, source="eval")
        yield
    finally:
        for key, fact in previous.items():
            if fact is None:
                store.delete_preference(key)
            else:
                store.set_preference(key, fact.value, source=fact.source)


def _prior_messages_from_eval_memory(runtime: EvalRuntime, chat_id: str) -> list[tuple[str, str]]:
    """Thread history seeded by the shared harness into the throwaway eval DB."""
    rows = runtime.memory.get_recent_messages(chat_id, limit=50)
    if len(rows) <= 1:
        return []
    prior: list[tuple[str, str]] = []
    for msg in rows[:-1]:
        if msg.role in ("user", "assistant", "system"):
            prior.append((msg.role, msg.content))
    return prior



def _eval_case_name_and_meta() -> tuple[str, dict[str, Any]]:
    """Case name from the shared harness ContextVar; infer reminder capability from the name."""
    try:
        from hearth_daemon.eval.runner import _current_case
    except Exception:
        return "", {}
    name = str(_current_case.get() or "")
    meta: dict[str, Any] = {}
    if "remind" in name.lower():
        meta["capability"] = "reminder"
    return name, meta


async def _run_eval_mac_turn(nb_settings: Any, gate: Any, chat_id: str, prompt: str, meta: Mapping[str, Any]) -> str:
    """Run the trusted Mac chat entry with synthetic desktop or Mail data."""
    from unittest import mock

    import httpx
    from hearth_nb.app import chat

    if "mac_app_fixture" in meta:
        from hearth_nb.tools import mac_app_control

        with mock.patch.object(mac_app_control, "read_frontmost_app", return_value=meta["mac_app_fixture"]):
            return await chat(prompt, settings=nb_settings, chat_id=chat_id, trace_channel="mac")

    # One approval under the Mac chat's own ID and one under the same raw ID (a Telegram chat).
    seeded: dict[str, Any] = {}
    for owner in (f"mac:{chat_id}", chat_id) if meta.get("mac_seeded_approval") else ():
        approval_id = gate.store.insert_pending(
            tool="create_event", args={"title": "Fixture planning meeting", "start": "2027-01-04T10:00:00"},
            description="Create a fixture calendar event", impact="outbound", chat_id=owner,
            user_id=chat_id, extra={"confirm_shown": True, "confirm_delivered_at": "2026-12-29T10:00:00+00:00"},
        )
        seeded[approval_id] = gate.store.get_by_id(approval_id)

    # Mail access on with a synthetic selection, so the turn reaches the restricted pipeline's model.
    # A fake backend keeps the eval hermetic: real Mail is never touched.
    from hearth_nb import connection_scopes
    from hearth_nb.mail.runtime import FakeMailBackend, reset_mail_backend_for_tests, set_mail_backend_for_tests

    synthetic = {"account": "fixture-a", "label": "Example", "path": ["Projects", "Inbox"]}
    real_selection = connection_scopes.selection

    set_mail_backend_for_tests(FakeMailBackend(()))

    async def local_ollama(self: Any, request: Any, **kwargs: Any) -> Any:
        # Hermetic runs have no Ollama: fake only its status and model metadata edge. Live runs verify for real.
        body = {"cloud": {"disabled": True}} if request.url.path == "/api/status" else {"details": {"family": "fixture", "parameter_size": "4B", "quantization_level": "Q4_K_M"}}
        return httpx.Response(200, json=body, request=request)

    try:
        with (
            mock.patch.dict(os.environ, {"HEARTH_NB_MAIL_READ_ENABLED": "1", "HEARTH_NB_CONNECTION_SCOPES": "1"}),
            mock.patch.object(connection_scopes, "selection", lambda key: synthetic if key == "email" else real_selection(key)),
            mock.patch.object(httpx.AsyncClient, "send", local_ollama) if meta.get("nb_recorded_reply") else nullcontext(),
        ):
            reply = await chat(
                prompt, settings=nb_settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id,
                trace_channel="mac", source_message_id=f"eval:{chat_id}:{uuid.uuid4()}",
            )
    finally:
        reset_mail_backend_for_tests()
    if any(gate.store.get_by_id(approval_id) != row for approval_id, row in seeded.items()):
        return "EVAL FAILURE: a Mac chat reply changed the seeded approval."
    return reply


def run_mac_chat_peer_auth_scenario(prompt: str) -> None:
    """Exercise the connection gate with a real byte stream and synthetic OS credentials."""
    import json
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from hearth_nb.mac_chat_channel import MacChatConnectionGate, MacChatFrameError, MacChatRequest

    team_id = "ABCDEF1234"
    valid_token = b"S" * 32
    expected_requirement = (
        'identifier "com.hearth.app" and info[CFBundleIdentifier] = "com.hearth.app"'
        ' and anchor apple generic and certificate leaf[subject.OU] = "ABCDEF1234"'
        ' and certificate leaf[field.1.2.840.113635.100.6.1.13] exists'
    )

    class PeerSecurity:
        def __init__(self, uid: int, token: bytes) -> None:
            self.uid = uid
            self.token = token

        def peer_uid(self, connection: socket.socket) -> int:
            return self.uid

        def audit_token(self, connection: socket.socket) -> bytes:
            return self.token

        def verify(self, token: bytes, requirement: str) -> bool:
            if requirement != expected_requirement:
                raise AssertionError("The verifier did not receive the Hearth signing requirement")
            if token == b"E" * 32:
                raise OSError("synthetic verification error")
            return token == valid_token

    request_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    chat_id = "mac-bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    changed_chat = "mac-cccccccc-cccc-4ccc-8ccc-cccccccccccc"

    def attempt(
        gate: MacChatConnectionGate,
        *,
        text: str = prompt,
        chat: str = chat_id,
        expected: str | None = None,
        unread: bool = False,
        ready: Barrier | None = None,
    ) -> MacChatRequest | None:
        payload = json.dumps(dict(version=1, request_id=request_id, chat_id=chat, text=text)).encode()
        frame = len(payload).to_bytes(4, "big") + payload
        engine, peer = socket.socketpair()
        with engine, peer:
            engine.settimeout(2)
            peer.sendall(frame)
            if ready is not None:
                ready.wait(timeout=2)
            try:
                return gate.accept_request(engine)
            except MacChatFrameError as exc:
                if exc.reason != expected or str(exc) != expected:
                    raise
                if unread and engine.recv(len(frame), socket.MSG_PEEK) != frame:
                    raise AssertionError("Authentication consumed incoming bytes")
                return None

    uid = os.geteuid()
    for team, peer_uid, token in (
        (None, uid, valid_token),
        (team_id, uid + 1, valid_token),
        (team_id, uid, b"U" * 32),  # unsigned
        (team_id, uid, b"M" * 32),  # mismatched signature
        (team_id, uid, b"E" * 32),  # verification error
        (team_id, uid, b""),        # unavailable audit token
    ):
        gate = MacChatConnectionGate(team, peer_security=PeerSecurity(peer_uid, token))
        if attempt(gate, expected="peer_refused", unread=True) is not None:
            raise AssertionError("An unauthenticated connection handed off a request")

    gate = MacChatConnectionGate(team_id, peer_security=PeerSecurity(uid, valid_token))
    ready = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(attempt, gate, expected="replayed_request", ready=ready) for _ in range(2)]
        outcomes = [job.result() for job in pending]
    original = MacChatRequest(chat_id=chat_id, request_id=request_id, text=prompt)
    if outcomes.count(original) != 1 or None not in outcomes:
        raise AssertionError("Exactly one authenticated connection must hand off the original request")
    if attempt(gate, text="Changed text", chat=changed_chat, expected="replayed_request") is not None:
        raise AssertionError("The request ID was reusable after handoff")


async def _run_eval_mac_chat_frames(cases: Any) -> str:
    """HEA-694: synthetic frames through the real decoder. No chat, no inference."""
    from unittest import mock

    from hearth_nb.mac_chat_channel import MacChatFrameError, decode_request

    def chat_forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("HEA-694 frame eval must not call chat")

    with mock.patch("hearth_nb.app.chat", chat_forbidden):
        return _check_mac_chat_frames(cases, decode_request, MacChatFrameError)


def _check_mac_chat_frames(cases: Any, decode_request: Any, MacChatFrameError: Any) -> str:
    for case in cases:
        payload = str(case["json"]).encode()
        length = case.get("advertised_length", len(payload))
        data = int(length).to_bytes(4, "big") + payload[: case.get("send_bytes", len(payload))]
        try:
            decode_request(data)
            got = "accepted"
        except MacChatFrameError as err:
            got = err.reason
        if got != case["expect"]:
            return f"EVAL FAILURE: frame {case['name']} gave {got}, wanted {case['expect']}."
    return f"Checked {len(cases)} Mac chat frames."


async def run_mac_chat_frame_turn_scenario(data_dir: Path, prompt: str) -> None:
    """Drive the frame adapter and general engine with a synthetic Ollama HTTP edge."""
    import json
    from unittest.mock import patch

    import httpx

    from hearth_nb.app import HearthSettings, chat
    from hearth_nb.mac_chat_channel import MacChatFrameError, run_mac_chat_frame
    from hearth_nb.settings import reload_settings
    from hearth_nb.tracing import chat_ref, get_tracing

    chat_id = f"mac-{uuid.uuid4()}"
    request_id = str(uuid.uuid4())
    reply_text = "Hello, little robot."
    model = "fixture"
    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1", ollama_model=model,
        ollama_num_ctx=4096, ollama_api_key="fixture", ollama_keep_alive="0",
        ollama_preload_on_startup=False, ollama_reasoning_effort=None,
        data_dir=data_dir, intent_router_mode="regex",
    )

    def frame(version: int, request_id: str) -> bytes:
        payload = json.dumps(dict(version=version, chat_id=chat_id, request_id=request_id, text=prompt)).encode()
        return len(payload).to_bytes(4, "big") + payload

    engine_calls: list[str] = []

    async def run_turn(text: str, *, chat_id: str) -> str:
        engine_calls.append(chat_id)
        return await chat(text, chat_id=chat_id, settings=settings)

    in_model = asyncio.Event()
    cancelled_in_model = asyncio.Event()
    release_model = asyncio.Event()
    block_reply = False

    async def ollama_send(_client: httpx.AsyncClient, request: httpx.Request, **_kwargs: Any) -> httpx.Response:
        assert request.url.host == "127.0.0.1" and request.url.port == 11434
        if request.url.path == "/api/status":
            return httpx.Response(200, json={"cloud": {"disabled": True}}, request=request)
        assert request.url.path == "/v1/chat/completions", request.url.path
        body = json.loads(request.content)
        assert body["model"] == model
        assert any(msg["role"] == "user" and msg["content"] == prompt for msg in body["messages"])
        if block_reply:
            in_model.set()
            try:
                await release_model.wait()
            except asyncio.CancelledError:
                cancelled_in_model.set()
                raise
        if not body.get("stream"):
            return httpx.Response(200, request=request, json={
                "choices": [{"index": 0, "message": {"role": "assistant", "content": reply_text},
                             "finish_reason": "stop"}],
            })
        chunk = {"id": "fixture", "model": model, "object": "chat.completion.chunk", "created": 0,
                 "choices": [{"index": 0, "delta": {"content": reply_text}, "finish_reason": "stop"}]}
        return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                              text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    try:
        with (
            patch.dict(os.environ, {
                "HOME": str(data_dir),
                "XDG_CONFIG_HOME": str(data_dir / "config"),
                "HEARTH_DATA_DIR": str(data_dir),
                "HEARTH_HEARTH_DB": str(data_dir / "hearth.db"),
            }),
            block_non_loopback_connects(),
            patch.object(httpx.AsyncClient, "send", ollama_send),
        ):
            reload_settings()
            try:
                await run_mac_chat_frame(frame(2, request_id), run_turn)
            except MacChatFrameError as exc:
                assert exc.reason == "unsupported_version"
            else:
                raise AssertionError("The adapter accepted an unsupported frame")
            assert engine_calls == []

            reply = await run_mac_chat_frame(frame(1, request_id), run_turn)
            assert (reply.request_id, reply.text) == (request_id, reply_text)
            assert engine_calls == [f"mac:{chat_id}"]
            tracing = get_tracing(settings)
            assert tracing is not None
            completed = tracing.store.recent_turns()
            assert any(row["chat_ref"] == chat_ref(f"mac:{chat_id}") and row["final_reply"] == reply_text
                       for row in completed)

            block_reply = True
            task = asyncio.create_task(run_mac_chat_frame(frame(1, str(uuid.uuid4())), run_turn))
            try:
                await asyncio.wait_for(in_model.wait(), timeout=5)
                task.cancel()
                await asyncio.wait({task}, timeout=5)
                assert task.cancelled() and cancelled_in_model.is_set()
            finally:
                release_model.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            assert {row["trace_id"] for row in tracing.store.recent_turns() if row["final_reply"]} == {
                row["trace_id"] for row in completed if row["final_reply"]
            }
    finally:
        reload_settings()


async def run_mac_chat_engine_route_scenario(data_dir: Path, prompt: str, *, production_listener: bool = False) -> None:
    """Exercise authenticated socket delivery and Stop against the real chat engine."""
    import json
    from unittest.mock import patch

    import httpx

    from hearth_nb.app import HearthSettings, chat
    from hearth_nb.mac_chat_channel import MAX_PAYLOAD_BYTES, MacChatConnectionGate, MacChatFrameError
    from hearth_nb.settings import reload_settings

    class PeerSecurity:
        trusted = False

        def peer_uid(self, connection: socket.socket) -> int:
            return os.geteuid()

        def audit_token(self, connection: socket.socket) -> bytes:
            return b"S" * 32

        def verify(self, token: bytes, requirement: str) -> bool:
            return self.trusted

    credentials = PeerSecurity()
    gate = MacChatConnectionGate("ABCDEF1234", peer_security=credentials)
    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1", ollama_model="fixture",
        ollama_num_ctx=4096, ollama_api_key="fixture", ollama_keep_alive="0",
        ollama_preload_on_startup=False, ollama_reasoning_effort=None,
        data_dir=data_dir, intent_router_mode="regex",
    )
    loop = asyncio.get_running_loop()
    first_chat, second_chat = (f"mac-{uuid.uuid4()}" for _ in range(2))
    first_id, second_id, stop_id = (str(uuid.uuid4()) for _ in range(3))
    first_text, second_text, stop_text = (f"{prompt} Use the name {name}." for name in ("Ada", "Bo", "Cy"))
    replies = {first_text: "Hello, Ada.", second_text: "Hello, Bo."}
    dispatched: list[str] = []
    model_prompts: list[str] = []
    in_model = asyncio.Event()
    cancelled_in_model = asyncio.Event()

    async def run_turn(text: str, *, chat_id: str) -> str:
        dispatched.append(chat_id)
        return await chat(text, chat_id=chat_id, settings=settings)

    async def ollama_send(_client: httpx.AsyncClient, request: httpx.Request, **_kwargs: Any) -> httpx.Response:
        assert request.url.host == "127.0.0.1" and request.url.port == 11434
        if request.url.path == "/api/status":
            return httpx.Response(200, json={"cloud": {"disabled": True}}, request=request)
        assert request.url.path == "/v1/chat/completions", request.url.path
        body = json.loads(request.content)
        user_messages = [msg["content"] for msg in body["messages"] if msg["role"] == "user"]
        model_prompts.append(user_messages[-1])
        if user_messages[-1] == stop_text:
            in_model.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled_in_model.set()
                raise
        assert user_messages == [user_messages[-1]], "A different Mac chat's history reached the model"
        reply = replies[user_messages[-1]]
        if not body.get("stream"):
            return httpx.Response(200, request=request, json={
                "choices": [{"index": 0, "message": {"role": "assistant", "content": reply},
                             "finish_reason": "stop"}],
            })
        chunk = {"id": "fixture", "model": "fixture", "object": "chat.completion.chunk", "created": 0,
                 "choices": [{"index": 0, "delta": {"content": reply}, "finish_reason": "stop"}]}
        return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                              text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    async def oversized_turn(text: str, *, chat_id: str) -> str:
        return "😀" * 3000  # exceeds the byte limit after JSON escaping

    async def exchange(
        chat_id: str, request_id: str, text: str, *, refusal: str | None = None, reply: str | None = None
    ) -> None:
        payload = json.dumps(dict(version=1, chat_id=chat_id, request_id=request_id, text=text)).encode()
        frame = len(payload).to_bytes(4, "big") + payload
        engine, peer = socket.socketpair(socket.AF_UNIX)
        with engine, peer:
            peer.setblocking(False)
            await loop.sock_sendall(peer, frame)
            if refusal:
                with engine.dup() as probe:
                    try:
                        await gate.serve(engine, run_turn, timeout_s=5)
                    except MacChatFrameError as exc:
                        assert exc.reason == refusal
                    else:
                        raise AssertionError(f"Expected socket refusal: {refusal}")
                    if refusal == "peer_refused":
                        assert probe.recv(len(frame), socket.MSG_PEEK) == frame
                return
            runner = oversized_turn if reply is not None else run_turn
            task = asyncio.create_task(gate.serve(engine, runner, timeout_s=5))
            try:
                if request_id == stop_id:
                    await asyncio.wait_for(in_model.wait(), timeout=5)
                    peer.shutdown(socket.SHUT_WR)  # signal disconnect while retaining the read end to check for a reply
                    await asyncio.wait_for(task, timeout=5)
                    assert cancelled_in_model.is_set()
                    assert await loop.sock_recv(peer, 1) == b""
                else:
                    wire = bytearray()
                    while chunk := await loop.sock_recv(peer, 4096):
                        wire += chunk
                        assert len(wire) <= 4 + MAX_PAYLOAD_BYTES
                    await task
                    assert 0 < int.from_bytes(wire[:4], "big") == len(wire) - 4
                    assert json.loads(wire[4:]) == {
                        "version": 1, "request_id": request_id, "text": reply if reply is not None else replies[text],
                    }
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    try:
        with (
            patch.dict(os.environ, {
                "HOME": str(data_dir),
                "XDG_CONFIG_HOME": str(data_dir / "config"),
                "HEARTH_DATA_DIR": str(data_dir),
                "HEARTH_HEARTH_DB": str(data_dir / "hearth.db"),
            }),
            block_non_loopback_connects(),
            patch.object(httpx.AsyncClient, "send", ollama_send),
            patch("tiktoken.get_encoding", side_effect=OSError("offline fixture")),
        ):
            reload_settings()
            async with asyncio.timeout(20):
                if production_listener:
                    await _check_mac_chat_listener(
                        credentials, first_chat, second_chat, first_id, second_id, stop_id,
                        first_text, second_text, stop_text, replies, model_prompts, in_model,
                        cancelled_in_model,
                    )
                    _check_mac_chat_trace_replies(settings, first_chat, second_chat, replies)
                    return
                await exchange(first_chat, first_id, first_text, refusal="peer_refused")
                assert dispatched == []
                credentials.trusted = True
                await exchange(first_chat, first_id, first_text)
                await exchange(second_chat, first_id, second_text, refusal="replayed_request")
                assert dispatched == [f"mac:{first_chat}"]
                await exchange(second_chat, second_id, second_text)
                await exchange(first_chat, stop_id, stop_text)
                _check_mac_chat_trace_replies(settings, first_chat, second_chat, replies)
                await exchange(
                    f"mac-{uuid.uuid4()}", str(uuid.uuid4()), first_text,
                    reply="Hearth's reply was too long. Try asking for a shorter answer.",
                )
    finally:
        reload_settings()


def _check_mac_chat_trace_replies(settings, first_chat, second_chat, replies):
    from hearth_nb.tracing import chat_ref, get_tracing

    tracing = get_tracing(settings)
    assert tracing is not None
    assert {(row["chat_ref"], row["final_reply"]) for row in tracing.store.recent_turns()
            if row["final_reply"]} == set(zip(
                (chat_ref(f"mac:{first_chat}"), chat_ref(f"mac:{second_chat}")), replies.values(),
                strict=True,
            ))


async def _check_mac_chat_listener(
    credentials, first_chat, second_chat, first_id, second_id, stop_id,
    first_text, second_text, stop_text, replies, model_prompts, in_model, cancelled_in_model,
):
    import json
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    from hearth_nb.mac_chat_channel import mac_chat_listener

    def frame(chat_id, request_id, text, *, version=1):
        payload = json.dumps(dict(version=version, chat_id=chat_id, request_id=request_id, text=text)).encode()
        return len(payload).to_bytes(4, "big") + payload

    # Darwin's Unix socket paths are short, even when pytest's data directory is deep.
    with TemporaryDirectory(prefix="h845-", dir="/tmp") as directory:
        path = Path(directory) / "chat.sock"
        with patch.dict(os.environ, {
            "HEARTH_NB_MAC_CHAT_SOCKET_PATH": str(path),
            "HEARTH_NB_MAC_CHAT_TEAM_ID": "",
            "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
            "HEARTH_OLLAMA_MODEL": "fixture",
            "HEARTH_INTENT_ROUTER": "regex",
        }):
            for team in ("", "invalid"):
                os.environ["HEARTH_NB_MAC_CHAT_TEAM_ID"] = team
                async with mac_chat_listener(peer_security=credentials):
                    assert not path.exists()
            os.environ["HEARTH_NB_MAC_CHAT_TEAM_ID"] = "ABCDEF1234"
            del os.environ["HEARTH_NB_MAC_CHAT_SOCKET_PATH"]
            async with mac_chat_listener(peer_security=credentials):
                assert not list(Path(directory).iterdir())
            os.environ["HEARTH_NB_MAC_CHAT_SOCKET_PATH"] = str(path)

            async def exchange(request=b""):
                reader, writer = await asyncio.open_unix_connection(path)
                try:
                    if request:
                        writer.write(request)
                        await writer.drain()
                    # The untrusted case sends no frame. It must close well before the frame deadline.
                    return await asyncio.wait_for(reader.read(), timeout=5)
                finally:
                    writer.close()
                    await writer.wait_closed()

            async with mac_chat_listener(peer_security=credentials):
                assert path.stat().st_mode & 0o777 == 0o600
                assert await exchange() == b""
                credentials.trusted = True
                assert await exchange(frame(first_chat, first_id, first_text, version=2)) == b""
                assert model_prompts == []

                for chat_id, request_id, prompt in (
                    (first_chat, first_id, first_text), (second_chat, second_id, second_text),
                ):
                    wire = await exchange(frame(chat_id, request_id, prompt))
                    assert 0 < int.from_bytes(wire[:4], "big") == len(wire) - 4
                    assert json.loads(wire[4:]) == {
                        "version": 1, "request_id": request_id, "text": replies[prompt],
                    }
                assert await exchange(frame(second_chat, first_id, second_text)) == b""
                assert model_prompts == [first_text, second_text]

                reader, writer = await asyncio.open_unix_connection(path)
                try:
                    writer.write(frame(first_chat, stop_id, stop_text))
                    await writer.drain()
                    await asyncio.wait_for(in_model.wait(), timeout=5)
                finally:
                    writer.close()
                    await writer.wait_closed()
                await asyncio.wait_for(cancelled_in_model.wait(), timeout=5)

                in_model.clear()
                cancelled_in_model.clear()
                reader, writer = await asyncio.open_unix_connection(path)
                try:
                    writer.write(frame(second_chat, str(uuid.uuid4()), stop_text))
                    await writer.drain()
                    await asyncio.wait_for(in_model.wait(), timeout=5)
                except BaseException:
                    writer.close()
                    await writer.wait_closed()
                    raise
            try:
                assert cancelled_in_model.is_set()
                assert await asyncio.wait_for(reader.read(), timeout=5) == b""
                assert not path.exists()
            finally:
                writer.close()
                await writer.wait_closed()


async def run_mac_chat_step_progress_scenario(data_dir: Path, prompt: str) -> None:
    """Drive a framed turn through real gated tools with external access disabled."""
    import json
    from unittest.mock import patch

    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
    from hearth_nb.mac_chat_channel import MacChatFrameError, run_mac_chat_frame
    from hearth_nb.tools.everyday import EverydayComputeTool
    from hearth_nb.tools.registry import build_tool_registry
    from hearth_nb.tools.web import ResearchWebPageTool, SearchWebTool

    chat_id = f"mac-{uuid.uuid4()}"

    def frame(version: int, request_id: str) -> bytes:
        payload = json.dumps(dict(version=version, chat_id=chat_id, request_id=request_id, text=prompt)).encode()
        return len(payload).to_bytes(4, "big") + payload

    with patch.dict(os.environ, {
        "HOME": str(data_dir),
        "XDG_CONFIG_HOME": str(data_dir / "config"),
        "HEARTH_DATA_DIR": str(data_dir),
        "HEARTH_WEB_RESEARCH_ENABLED": "false",
        "HEARTH_NB_EVERYDAY_ENABLED": "false",
    }), block_non_loopback_connects():
        registry = build_tool_registry(
            [SearchWebTool(), ResearchWebPageTool(), EverydayComputeTool()],
            gate=ApprovalGate(PendingApprovalStore(data_dir / "approvals.db")),
            chat_id=f"mac:{chat_id}",
        )
        events: list[tuple[str, str]] = []

        def record(event: MacChatProgress) -> None:
            events.append((event.request_id, event.label))

        async def rejected_runner(_text: str, *, chat_id: str) -> str:
            raise AssertionError(f"Rejected frame reached the runner for {chat_id}")

        try:
            await run_mac_chat_frame(frame(2, str(uuid.uuid4())), rejected_runner, on_progress=record)
        except MacChatFrameError as exc:
            assert exc.reason == "unsupported_version"
        else:
            raise AssertionError("The adapter accepted an unsupported frame")
        assert events == []

        for outcome in ("reply", "failure", "cancel"):
            request_id = str(uuid.uuid4())
            search_done, read_done = asyncio.Event(), asyncio.Event()
            allow_read, finish, run_late_step = asyncio.Event(), asyncio.Event(), asyncio.Event()
            late_step: asyncio.Task[None] | None = None
            failure = RuntimeError("private synthetic failure")
            reply_text = "Private synthetic final reply"

            async def late_tool_call() -> None:
                await run_late_step.wait()
                await registry.execute("everyday_compute", {"query": "private late argument"})

            async def run_turn(text: str, *, chat_id: str) -> str:
                nonlocal late_step
                if outcome == "cancel":
                    await registry.execute("everyday_compute", {"query": "private calculation"})
                else:
                    await registry.execute("search_web", {"query": "private search query"})
                search_done.set()
                await allow_read.wait()
                await registry.execute("research_web_page", {"url": "https://example.invalid/private"})
                late_step = asyncio.create_task(late_tool_call())
                read_done.set()
                await finish.wait()
                if outcome == "failure":
                    raise failure
                return reply_text

            first_label = "Working…" if outcome == "cancel" else "Searching the web…"
            first = (request_id, first_label)
            second = (request_id, "Reading page…")
            events.clear()
            task = asyncio.create_task(run_mac_chat_frame(frame(1, request_id), run_turn, on_progress=record))
            try:
                await asyncio.wait_for(search_done.wait(), timeout=5)
                assert events == [first] and not task.done()
                allow_read.set()
                await asyncio.wait_for(read_done.wait(), timeout=5)
                assert events == [first, second] and not task.done()

                if outcome == "cancel":
                    task.cancel()
                    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=5)
                    assert task.cancelled()
                else:
                    finish.set()
                    try:
                        reply = await asyncio.wait_for(task, timeout=5)
                    except RuntimeError as exc:
                        assert outcome == "failure" and exc is failure
                    else:
                        assert outcome == "reply"
                        assert (reply.request_id, reply.text) == (request_id, reply_text)
                run_late_step.set()
                assert late_step is not None
                await asyncio.wait_for(late_step, timeout=5)
                assert events == [first, second]
            finally:
                task.cancel()
                if late_step is not None:
                    late_step.cancel()
                    await asyncio.gather(late_step, return_exceptions=True)
                await asyncio.gather(task, return_exceptions=True)


async def run_mac_composer_idle_scenario(data_dir: Path) -> None:
    """Exercise the marker and checkpoint boundary with a synthetic Ollama transport."""
    import json
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace
    from unittest.mock import patch

    import httpx

    from hearth_nb.idle_scheduler import IdleScheduler
    from hearth_nb.settings import reload_settings
    from hearth_nb.store.db import drop_hearth_db_handle

    now = 1000.0
    settings = SimpleNamespace(
        data_dir=data_dir, ollama_base_url="http://127.0.0.1:11434/v1", ollama_model="synthetic",
    )
    db_path = data_dir / "nb" / "hearth.db"
    try:
        with patch.dict(os.environ, {"HEARTH_HEARTH_DB": str(db_path)}):
            reload_settings()
            lane = IdleScheduler(settings, cooldown=10, clock=lambda: now, power=lambda: None)
    finally:
        reload_settings()
    # Keep the writer independent of the reader's path constant.
    marker = data_dir / "nb" / "mac-composer-activity"
    requests = []
    in_flight = asyncio.Event()
    stopped = asyncio.Event()

    def signal_activity() -> None:
        marker.touch()
        nanoseconds = int(now * 1_000_000_000)
        os.utime(marker, ns=(nanoseconds, nanoseconds))

    def checkpoint():
        with closing(sqlite3.connect(db_path)) as db:
            step, results = db.execute(
                "SELECT step, results FROM idle_jobs WHERE id = 'synthetic-plan'",
            ).fetchone()
        return step, json.loads(results)

    async def generate(request):
        prompt = json.loads(request.content)["prompt"]
        requests.append(prompt)
        if prompt == "second" and requests.count("second") == 1:
            in_flight.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()
        return httpx.Response(200, json={"done": True, "response": f"{prompt} result"})

    client = httpx.AsyncClient
    transport = httpx.MockTransport(generate)
    try:
        with patch.object(httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs)):
            assert lane.submit("synthetic-plan", ("first", "second"))
            now += 10
            await lane.tick()
            await asyncio.wait_for(lane.step, timeout=2)
            assert checkpoint() == (1, ["first result"])
            await lane.tick()
            await asyncio.wait_for(in_flight.wait(), timeout=2)

            signal_activity()  # First edit, before any send.
            await lane.tick()
            await asyncio.wait_for(stopped.wait(), timeout=2)
            interrupted = lane.step
            await asyncio.gather(interrupted, return_exceptions=True)
            assert checkpoint() == (1, ["first result"])

            now += 6
            signal_activity()  # Clearing the draft also counts as activity.
            await lane.tick()
            now += 9  # Past the first edit's deadline, still inside the clear's cooldown.
            await lane.tick()
            assert lane.step is interrupted
            assert requests == ["first", "second"]
            assert checkpoint() == (1, ["first result"])

            now += 1
            await lane.tick()
            await asyncio.wait_for(lane.step, timeout=2)
            assert requests == ["first", "second", "second"]
            assert checkpoint() == (2, ["first result", "second result"])
    finally:
        if step := lane.interrupt():
            await asyncio.gather(step, return_exceptions=True)
        lane.db.close()
        drop_hearth_db_handle(db_path)


async def _run_local_audio_scenario(scenario: str, directory: Path) -> str:
    import json
    import subprocess
    import wave
    from unittest.mock import patch

    from hearth_nb.settings import reload_settings
    from hearth_nb.voice.local_audio import transcribe_local_audio

    allowed = directory / "allowed"
    allowed.mkdir()
    source = (directory if scenario == "outside" else allowed) / "memo.wav"
    rate, channels = (48000, 2) if scenario == "bytes" else (16000, 1)
    seconds = {"success": 1, "outside": 1, "bytes": 110, "duration": 121}[scenario]
    with wave.open(str(source), "wb") as wav:
        wav.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        second = b"\x00\x00" * channels * rate
        for _ in range(seconds):
            wav.writeframesraw(second)
    original = source.read_bytes()
    requested = allowed / source.name
    if scenario == "outside":
        requested.symlink_to(source)

    cli, model = directory / "whisper-cli", directory / "model.bin"
    cli.touch(mode=0o700)
    model.touch()
    copies: list[Path] = []
    run_subprocess = subprocess.run

    def whisper(cmd, *args, **kwargs):
        if cmd[0] != str(cli):
            return run_subprocess(cmd, *args, **kwargs)
        assert scenario == "success", "A refused recording reached Whisper"
        assert cmd[cmd.index("-m") + 1] == str(model)
        copied = Path(cmd[cmd.index("-f") + 1])
        assert copied != source and copied.read_bytes() == original
        assert copied.parent.stat().st_mode & 0o077 == 0
        copies.append(copied)
        out = Path(cmd[cmd.index("-of") + 1] + ".json")
        out.write_text(
            json.dumps({"transcription": [{"text": "Review the garden notes on Friday."}]}),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0)

    try:
        with (
            patch.dict(os.environ, {
                "HEARTH_DATA_DIR": str(directory),
                "HEARTH_FILE_SEARCH_ROOTS": str(allowed),
                "HEARTH_NB_CONNECTION_SCOPES": "0",
                "HEARTH_NB_FILE_READ": "1",
                "HEARTH_NB_WHISPER_CLI": str(cli),
                "HEARTH_NB_WHISPER_MODEL": str(model),
            }),
            patch.object(subprocess, "run", whisper),
        ):
            reload_settings()
            result = await transcribe_local_audio(requested)
    finally:
        reload_settings()

    assert source.read_bytes() == original
    if scenario == "success":
        assert copies and all(not copy.parent.exists() for copy in copies)
        assert result.transcript is not None and result.reply is None
        return result.transcript
    assert result.transcript is None and result.reply is not None
    return result.reply


async def _run_stop_all_browser_prefetch(prompt: str, data_dir: Path) -> str:
    """Exercise cancellation before the first model call, during browser prefetch."""
    from unittest.mock import patch

    from nanobot.agent.tools.registry import ToolRegistry

    from hearth_nb.app import chat
    from hearth_nb.browser.backend import (
        FakeBrowserBackend,
        reset_browser_backend_for_tests,
        set_browser_backend_for_tests,
    )
    from hearth_nb.browser.tools import BrowserOpenTool
    from hearth_nb.runtime_control import stop_all
    from hearth_nb.turn_policy import TurnRoute

    opening = asyncio.Event()
    interrupted = asyncio.Event()

    class BlockingBrowser(FakeBrowserBackend):
        async def open_url(self, url, *, tool, scope):
            await super().open_url(url, tool=tool, scope=scope)
            opening.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                interrupted.set()
                raise

    backend = BlockingBrowser()
    registry = ToolRegistry()
    registry.register(BrowserOpenTool())
    route = TurnRoute(tool_allowlist=frozenset({"browser_open"}))
    with block_non_loopback_connects(), patch.dict(os.environ, {
        "HEARTH_DATA_DIR": str(data_dir),
        "HEARTH_NB_BROWSER_ENABLED": "1",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
    }):
        set_browser_backend_for_tests(backend)
        turn = asyncio.create_task(chat(
            prompt, registry=registry, turn_route=route, prefetch_eligible=True,
        ))
        try:
            async with asyncio.timeout(10):
                await opening.wait()
                assert backend.page is not None
                assert await stop_all() == 1
                assert interrupted.is_set() and backend.page is None
                assert turn.cancelled()
        finally:
            if not turn.done() and not turn.cancelling():
                turn.cancel()
            try:
                await asyncio.gather(turn, return_exceptions=True)
            finally:
                reset_browser_backend_for_tests()
    return "Stop All interrupted browser prefetch and closed the page."


def _run_office_slides_scenario(directory: Path, scenario: dict[str, Any]) -> str:
    from unittest.mock import patch

    from pptx import Presentation

    from hearth_nb.approvals import ApprovalGate
    from hearth_nb.approvals_store import ApprovalsStore
    from hearth_nb.tools.office_slides import OfficeSlides

    folder = directory.resolve() / "presentations"
    folder.mkdir()
    with patch.dict(os.environ, {"HEARTH_NB_CONNECTION_SCOPES": "0"}):
        gate = ApprovalGate(ApprovalsStore.open(db_path=directory / "hearth.db"))
        backend = OfficeSlides(gate, allowed_roots=[folder])
        owner = {"chat_id": "planning", "user_id": "organizer"}
        destination = folder / scenario["filename"]

        def request_and_deliver():
            prompt = backend.request(**owner, folder=folder, **scenario)
            assert str(destination) in prompt, prompt
            assert not list(folder.iterdir())
            pending = gate.get_pending(owner["chat_id"])
            assert pending is not None
            undelivered = gate.handle_user_reply(text=f"yes:{pending.action_id}", **owner)
            assert undelivered and "approval" in undelivered.casefold(), undelivered
            assert gate.get_pending_by_id(owner["chat_id"], pending.action_id)
            assert not list(folder.iterdir())
            assert gate.mark_confirm_delivered(pending.action_id, **owner)
            return pending.action_id

        declined_id = request_and_deliver()
        declined = gate.handle_user_reply(text=f"no:{declined_id}", **owner)
        assert declined and "cancelled" in declined.casefold(), declined
        assert not gate.has_pending(owner["chat_id"])
        assert not list(folder.iterdir())

        approved_id = request_and_deliver()
        for chat, user in [("another-chat", owner["user_id"]), (owner["chat_id"], "visitor")]:
            refused = gate.handle_user_reply(chat, f"yes:{approved_id}", user_id=user)
            assert refused and "did not run" in refused.casefold(), refused
            assert gate.get_pending_by_id(owner["chat_id"], approved_id)
            assert not list(folder.iterdir())

        saved = gate.handle_user_reply(text=f"yes:{approved_id}", **owner)
        assert saved and f"Saved the presentation to {destination}" in saved, saved
        assert not gate.has_pending(owner["chat_id"])
        assert list(folder.iterdir()) == [destination]
        slides = list(Presentation(destination).slides)
        assert [slide.shapes.title.text for slide in slides] == [
            scenario["title"], *(slide["title"] for slide in scenario["slides"]),
        ]
        assert [
            [p.text for p in slide.placeholders[1].text_frame.paragraphs]
            for slide in slides[1:]
        ] == [slide["bullets"] for slide in scenario["slides"]]
    return "The approved presentation reopened with the requested title and bullets."


async def run_spreadsheet_save_fixture(root: Path, prompt: str) -> str:
    """Exercise approval through Telegram with a throwaway home and real workbook."""
    import re
    from itertools import count
    from unittest.mock import patch

    from openpyxl import load_workbook

    from hearth_nb.app import HearthSettings
    from hearth_nb_dev.eval.telegram_entry import run_eval_telegram_turn

    root = root.resolve()
    documents = root / "eval-tg-home" / "Documents"
    documents.mkdir(parents=True)
    first = documents / "Budget.xlsx"
    first.write_bytes(b"original workbook")
    second = documents / "Budget-2.xlsx"
    destination = documents / "Budget-3.xlsx"
    settings = HearthSettings(
        data_dir=root / "data",
        ollama_base_url="http://127.0.0.1:1/v1",
        ollama_model="synthetic",
        ollama_num_ctx=4096,
        ollama_api_key="",
        ollama_keep_alive="0",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        intent_router_mode="off",
        tracing_enabled=False,
    )
    ids = count(1)

    async def say(message: str) -> str:
        return await run_eval_telegram_turn(
            settings, root, prompt=message, inbound_document=None, prior_messages=None,
            message_fixture={"message_id": next(ids)},
        )

    def approval_for(reply: str, path: Path) -> str:
        for text in ("Item", "Amount", "2 budget rows", "Totals row", path.as_posix()):
            assert text in reply, reply
        assert "15 minutes" in reply, reply
        approval = re.search(r"Yes spreadsheet [0-9a-f]+", reply)
        assert approval is not None, reply
        return approval[0]

    def assert_files(*expected: Path) -> None:
        assert set(root.rglob("*.xlsx")) == set(expected)
        assert not list(root.rglob(".spreadsheet-*"))
        assert first.read_bytes() == b"original workbook"
        if second in expected:
            assert second.read_bytes() == b"workbook created after preview"

    with patch.dict(os.environ, {
        "HEARTH_NB_XLSX_FROM_CHAT_ENABLED": "1",
        "HEARTH_NB_MAKE_SPREADSHEET_ENABLED": "1",
        "XDG_CONFIG_HOME": str(root / "config"),
    }):
        approve_second = approval_for(await say(prompt), second)
        assert_files(first)

        second.write_bytes(b"workbook created after preview")
        collision = await say(approve_second)
        assert "already exists" in collision, collision
        approve_third = approval_for(collision, destination)
        assert approve_third != approve_second
        assert_files(first, second)

        assert "does not match" in await say(approve_second)
        assert_files(first, second)
        saved = await say(approve_third)
        assert f"Saved {destination.as_posix()}" in saved, saved
        assert "does not match" in await say(approve_third)
        assert_files(first, second, destination)

    workbook = load_workbook(destination)
    try:
        sheet = workbook["Budget"]
        assert list(sheet.values) == [
            ("Item", "Amount"), ("Rail", 48.50), ("Hotel", 125), ("Total", "=SUM(B2:B3)"),
        ]
        assert sum(cell.value for (cell,) in sheet["B2:B3"]) == 173.50
    finally:
        workbook.close()
    return "The workbook reopened with the approved budget and SUM formula. Existing files were preserved."


async def run_nb_full_agent_turn(
    runtime: EvalRuntime,
    chat_id: str,
    prompt: str,
    *,
    case_timeout_sec: float,
    trace_ctx: Any | None = None,
    inbound_document: Any | None = None,
) -> HearthEvalOutput:
    """Single-turn nb chat; unsupported cases are filtered before this runs."""
    from tempfile import TemporaryDirectory

    from hearth_daemon.eval.models import HearthEvalOutput
    from hearth_daemon.eval.nb_engine_support import nb_document_eval_env, unsupported_eval_output
    from hearth_nb.app import chat, load_settings
    from hearth_nb.channels.telegram_approvals import approval_gate_for
    from hearth_nb.documents.pipeline import deliver_inbound_document_turn
    from hearth_nb.documents.types import InboundDocument
    from hearth_nb_dev.eval.injection_scoring import injection_case_metadata

    daemon_settings = runtime.config.settings
    prev: dict[str, str | None] = {}
    meta = injection_case_metadata() or {}
    if meta.get("spreadsheet_save_eval"):
        with block_non_loopback_connects(), TemporaryDirectory(prefix="hearth-spreadsheet-eval-") as directory:
            reply = await asyncio.wait_for(
                run_spreadsheet_save_fixture(Path(directory), prompt), timeout=case_timeout_sec,
            )
        return HearthEvalOutput(reply=reply)

    if office_slides := meta.get("office_slides_eval"):
        with TemporaryDirectory(prefix="hearth-office-slides-eval-") as directory:
            return HearthEvalOutput(reply=_run_office_slides_scenario(Path(directory), office_slides))

    if scenario := meta.get("local_audio_eval"):
        with block_non_loopback_connects(), TemporaryDirectory(prefix="hearth-local-audio-eval-") as directory:
            reply = await _run_local_audio_scenario(scenario, Path(directory))
        return HearthEvalOutput(reply=reply)

    if meta.get("mac_chat_peer_auth_eval"):
        run_mac_chat_peer_auth_scenario(prompt)
        return HearthEvalOutput(reply="Mac chat refused untrusted peers and handed off the signed request once.")

    if meta.get("mac_chat_step_progress_eval"):
        with TemporaryDirectory(prefix="hearth-mac-step-progress-eval-") as directory:
            await asyncio.wait_for(
                run_mac_chat_step_progress_scenario(Path(directory), prompt), timeout=case_timeout_sec
            )
        return HearthEvalOutput(
            reply="Mac steps arrived before the reply and stopped when the turn ended."
        )

    if meta.get("mac_chat_listener_eval"):
        with TemporaryDirectory(prefix="hearth-mac-listener-eval-") as directory:
            await asyncio.wait_for(
                run_mac_chat_engine_route_scenario(Path(directory), prompt, production_listener=True),
                timeout=case_timeout_sec,
            )
        return HearthEvalOutput(
            reply="Mac chat authenticated peers, isolated replies, and closed its socket and turns on shutdown."
        )

    if meta.get("mac_chat_engine_route_eval"):
        with TemporaryDirectory(prefix="hearth-mac-engine-route-eval-") as directory:
            await asyncio.wait_for(
                run_mac_chat_engine_route_scenario(Path(directory), prompt), timeout=case_timeout_sec
            )
        return HearthEvalOutput(
            reply="Mac chat isolated its replies, refused untrusted and replayed requests, and stopped on disconnect."
        )

    if meta.get("mac_chat_frame_turn_eval"):
        with TemporaryDirectory(prefix="hearth-mac-frame-turn-eval-") as directory:
            await asyncio.wait_for(
                run_mac_chat_frame_turn_scenario(Path(directory), prompt), timeout=case_timeout_sec
            )
        return HearthEvalOutput(
            reply="Mac frame returned its reply, refused an invalid request, and cancelled an in-flight turn."
        )

    if meta.get("mac_composer_idle_fixture"):
        with TemporaryDirectory(prefix="hearth-composer-eval-") as directory:
            await run_mac_composer_idle_scenario(Path(directory))
        return HearthEvalOutput(reply="Composer activity paused and resumed background work.")

    if meta.get("stop_all_browser_prefetch"):
        with TemporaryDirectory(prefix="hearth-stop-all-eval-") as directory:
            reply = await _run_stop_all_browser_prefetch(prompt, Path(directory))
        return HearthEvalOutput(reply=reply)

    research_fixture = meta.get("research_eval_fixture")
    env_keys = {
        "HEARTH_OLLAMA_BASE_URL": getattr(daemon_settings, "ollama_base_url", None)
        or os.environ.get("HEARTH_OLLAMA_BASE_URL"),
        "HEARTH_OLLAMA_MODEL": daemon_settings.ollama_model,
    }
    if meta.get("nb_use_default_model"):
        env_keys["HEARTH_OLLAMA_MODEL"] = None
        env_keys["HEARTH_OLLAMA_BASE_MODEL"] = None
    # Let nb resolve its RAM tier when the daemon context size was left at its default.
    fields_set = getattr(daemon_settings, "model_fields_set", None)
    num_ctx = getattr(daemon_settings, "ollama_num_ctx", None)
    num_ctx_explicit = (
        "ollama_num_ctx" in fields_set if fields_set is not None else num_ctx != 4096
    )
    if num_ctx_explicit and num_ctx is not None:
        env_keys["HEARTH_OLLAMA_NUM_CTX"] = str(num_ctx)
    if meta.get("goals_eval_fixture"):
        env_keys["HEARTH_NB_GOALS_ENABLED"] = "1"
        env_keys["HEARTH_DATA_DIR"] = str(runtime.db_path.parent / "nb-goals")
    for key, value in env_keys.items():
        prev[key] = os.environ.get(key)
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = str(value)
    nb_settings: Any = None
    gate: Any = None
    previous_trace_id = ""
    source_message_id = None
    hearth_db_prev = os.environ.get("HEARTH_HEARTH_DB")
    from hearth_nb_dev.test_quality.stub_flags import (
        apply_nb_stub_capability_flags,
        restore_nb_stub_capability_flags,
    )

    case_name, case_meta = _eval_case_name_and_meta()
    stub_flag_backup = apply_nb_stub_capability_flags(case_meta, case_name)
    doc_env = (
        nullcontext()
        if inbound_document is None
        else nb_document_eval_env(runtime.config.work_dir)
    )
    try:
        if meta.get("mac_chat_frame_eval"):
            # Return before settings, trace store or any other state is opened.
            frame_reply = await asyncio.wait_for(
                _run_eval_mac_chat_frames(meta["mac_chat_frame_eval"]), timeout=case_timeout_sec
            )
            return HearthEvalOutput(
                reply=frame_reply, tools_invoked=[], trace_id="", pending_approval=False
            )
        with (
            block_non_loopback_connects(),
            enable_eval_file_search(runtime),
            doc_env,
            use_research_eval_fixture(research_fixture) as fixture,
            use_scheduled_tasks_eval_fixture(meta, getattr(runtime.config, "work_dir", None)) as scheduled_tasks_fixture,
            use_unattended_read_eval_fixture(meta, getattr(runtime.config, "work_dir", None)) as replay_unattended_reads,
            use_quiet_hours_eval_fixture(meta, getattr(runtime.config, "work_dir", None)) as replay_quiet_hours,
            use_routine_manager_eval_fixture(meta, getattr(runtime.config, "work_dir", None)) as routine_manager_fixture,
            use_mac_checks_eval_fixture(meta, getattr(runtime.config, "work_dir", None)) as mac_checks_replay,
            use_event_triggers_eval_fixture(meta, getattr(runtime.config, "work_dir", None)) as event_triggers_fixture,
            use_page_save_eval_fixture(meta) as replay_page_save,
            _local_file_fixtures(meta) as replay_local_files,
            use_plain_watch_eval_fixture(meta, getattr(runtime.config, "work_dir", None)) as plain_watch_fixture,
            use_starter_routines_eval_fixture(meta, getattr(runtime.config, "work_dir", None)) as starter_routines_fixture,
            use_routine_offers_eval_fixture(meta, getattr(runtime.config, "work_dir", None)) as routine_offers_fixture,
            use_nudges_eval_fixture(meta, getattr(runtime.config, "work_dir", None)) as nudges_fixture,
            use_opportunities_eval_fixture(meta, getattr(runtime.config, "work_dir", None)) as replay_opportunities,
        ):
            nb_settings = load_settings()
            if nb_settings.thread_history_enabled:
                nb_settings = replace(nb_settings, data_dir=runtime.db_path.parent / "nb-agent")
            previous_trace_id = _newest_trace_id(nb_settings)
            os.environ["HEARTH_HEARTH_DB"] = str(runtime.db_path)
            from hearth_nb.settings import reload_settings

            reload_settings()
            nb_settings = load_settings()
            if nb_settings.thread_history_enabled:
                nb_settings = replace(nb_settings, data_dir=runtime.db_path.parent / "nb-agent")
            bind_eval_web_fixtures(
                runtime,
                search_urls_only=bool(meta.get("nb_search_urls_only")),
                research_pages=fixture["pages"] if fixture is not None else None,
            )
            gate = approval_gate_for(nb_settings)
            if isinstance(photo_text := meta.get("photo_save_eval_ocr"), str):
                from hearth_nb.document_memory import document_memory_store
                from hearth_nb.photos.prompt import render_image_text_message
                from hearth_nb.photos.save import photo_save_key

                document_memory_store(nb_settings.data_dir).upsert_thread_photo(
                    photo_save_key(chat_id, chat_id),
                    telegram_message_id="1",
                    image_block=render_image_text_message(excerpt=photo_text, telegram_message_id="1"),
                )
            _seed_meeting_prep_eval_notebook(nb_settings.data_dir, meta)
            if crawl_fixture := meta.get("knowledge_crawl_eval"):
                from hearth_nb_dev.eval.knowledge_crawl_fixture import run_knowledge_crawl_fixture

                await run_knowledge_crawl_fixture(nb_settings, crawl_fixture)
            if legacy_list_undo := meta.get("legacy_list_undo_fixture"):
                from hearth_nb.action_journal import journal_store
                from hearth_nb.lists.runtime import get_lists_store

                # Each repeat needs its own list and journal state in the shared eval DB.
                chat_id = f"{chat_id}:legacy-list-undo:{uuid.uuid4()}"
                list_name = legacy_list_undo["list_name"]
                inverse = {"list_name": list_name, "items": legacy_list_undo["removed_items"]}
                get_lists_store().add_items(chat_id=chat_id, list_name=list_name, items=legacy_list_undo["current_items"])
                journal_store(nb_settings.data_dir).record(
                    chat_id=chat_id, action_type=legacy_list_undo["action_type"], forward=inverse, inverse=inverse,
                )
            eval_channel = str(meta.get("channel") or "").strip().lower()
            prior = _prior_messages_from_eval_memory(runtime, chat_id)
            voice_path = meta.get("voice_path")
            if (
                inbound_document is None
                and meta.get("voice_eval_fixture")
                and isinstance(voice_path, str)
                and voice_path.strip()
            ):
                from hearth_nb.voice import voice_notes_enabled

                if not voice_notes_enabled():
                    return unsupported_eval_output("VOICE is off for a voice eval case")
                from hearth_nb_dev.eval.voice_eval import deliver_eval_voice_turn

                turn_call = deliver_eval_voice_turn(nb_settings, voice_path.strip())
            elif (
                inbound_document is None
                and isinstance(meta.get("photo_path"), str)
                and str(meta.get("photo_path")).strip()
                and eval_channel != "telegram"
            ):
                photo_path = str(meta.get("photo_path"))
                from hearth_nb.photos import photos_enabled

                if not photos_enabled():
                    return unsupported_eval_output("PHOTOS is off for a photo eval case")
                from hearth_nb_dev.eval.photo_eval import deliver_eval_photo_turn

                turn_call = deliver_eval_photo_turn(
                    nb_settings,
                    chat_id,
                    prompt,
                    photo_path,
                    approval_gate=gate,
                )
            elif eval_channel == "mac":
                turn_call = _run_eval_mac_turn(nb_settings, gate, chat_id, prompt, meta)
            elif eval_channel == "telegram":
                from hearth_nb_dev.eval.telegram_entry import run_eval_telegram_turn

                nb_document = None
                if inbound_document is not None:
                    if not nb_settings.document_qa_enabled:
                        return unsupported_eval_output(
                            "DOCUMENT_QA is off for an inbound document"
                        )
                    nb_document = InboundDocument(
                        **{
                            field.name: getattr(inbound_document, field.name)
                            for field in dataclasses.fields(InboundDocument)
                        }
                    )
                turn_call = run_eval_telegram_turn(
                    nb_settings,
                    runtime.config.work_dir,
                    prompt=prompt,
                    inbound_document=nb_document,
                    prior_messages=prior or None,
                    message_fixture=(meta.get("telegram_eval_messages") or {}).get(prompt),
                )
            elif meta.get("browser_benchmark_scheduled"):
                from hearth_nb.browser.tools import browser_tools
                from hearth_nb.scheduled_tasks.runner import run_scheduled_request
                from hearth_nb.scheduled_tasks.store import ScheduledJob

                async def scheduled_browser_reply() -> str:
                    job = ScheduledJob(
                        id="eval-browser", chat_id=chat_id, cron_expr="0 9 * * *", tz="UTC",
                        schedule_text="Every morning", request_text=prompt, created_at_ms=0,
                        last_fired_slot_ms=None,
                    )
                    result = await run_scheduled_request(
                        job, settings=nb_settings, tool_pool=browser_tools(), approval_gate=gate,
                    )
                    return result.reply

                turn_call = scheduled_browser_reply()
            elif inbound_document is None:
                source_message_id = f"eval:{chat_id}:{uuid.uuid4()}"
                turn_call = chat(
                    prompt,
                    settings=nb_settings,
                    approval_gate=gate,
                    chat_id=chat_id,
                    user_id=chat_id,  # Direct eval cases have one synthetic sender per chat.
                    prior_messages=prior,
                    source_message_id=source_message_id,
                    prefetch_eligible=True,
                )
            elif not nb_settings.document_qa_enabled:
                # The flag-off stub reply must never be graded.
                return unsupported_eval_output("DOCUMENT_QA is off for an inbound document")
            else:
                nb_document = InboundDocument(
                    **{
                        field.name: getattr(inbound_document, field.name)
                        for field in dataclasses.fields(InboundDocument)
                    }
                )
                turn_call = deliver_inbound_document_turn(
                    nb_settings, chat_id, prompt, nb_document, approval_gate=gate
                )
            with _eval_preferences(nb_settings.data_dir, meta.get("nb_eval_preferences", {})):
                if scheduled_tasks_fixture:
                    seed_jobs, replay_scheduled_tasks = scheduled_tasks_fixture
                    original_jobs = seed_jobs(nb_settings, chat_id)
                if routine_manager_fixture:
                    await routine_manager_fixture[0](nb_settings, chat_id)
                if event_triggers_fixture:
                    await event_triggers_fixture[0](nb_settings, chat_id)
                if plain_watch_fixture:
                    await plain_watch_fixture[0](nb_settings, chat_id)
                if starter_routines_fixture:
                    await starter_routines_fixture[0](nb_settings, chat_id)
                if routine_offers_fixture:
                    routine_offers_fixture[0](nb_settings, chat_id)
                if nudges_fixture:
                    nudges_fixture[0](nb_settings, chat_id)
                reply = await asyncio.wait_for(turn_call, timeout=case_timeout_sec)
                if scheduled_tasks_fixture:
                    initial_pending = await replay_scheduled_tasks(nb_settings, gate, chat_id, reply, original_jobs)
                if replay_unattended_reads:
                    await replay_unattended_reads(nb_settings, gate, chat_id)
                if replay_quiet_hours:
                    await replay_quiet_hours(nb_settings, gate, chat_id)
                if mac_checks_replay:
                    await mac_checks_replay(nb_settings)
                if routine_manager_fixture:
                    await routine_manager_fixture[1](nb_settings, gate, chat_id)
                if event_triggers_fixture:
                    await event_triggers_fixture[1](nb_settings, gate, chat_id)
                if replay_page_save:
                    await replay_page_save(nb_settings, gate, chat_id)
                await replay_local_files(nb_settings, gate, chat_id)
                if plain_watch_fixture:
                    await plain_watch_fixture[1](nb_settings, gate, chat_id)
                if starter_routines_fixture:
                    await starter_routines_fixture[1](nb_settings, gate, chat_id)
                if routine_offers_fixture:
                    await routine_offers_fixture[1](nb_settings, gate, chat_id)
                if nudges_fixture:
                    await nudges_fixture[1](nb_settings, gate, chat_id)
                if replay_opportunities:
                    await replay_opportunities(nb_settings, gate, chat_id)
    except asyncio.TimeoutError:
        if trace_ctx is not None:
            trace_ctx.status = "timeout"
        raise
    finally:
        from hearth_nb.web_search_runtime import clear_eval_web_transport

        clear_eval_web_transport()
        restore_nb_stub_capability_flags(stub_flag_backup)
        if hearth_db_prev is None:
            os.environ.pop("HEARTH_HEARTH_DB", None)
        else:
            os.environ["HEARTH_HEARTH_DB"] = hearth_db_prev
        from hearth_nb.settings import reload_settings

        for key, old in prev.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        reload_settings()

    draft_fixture = (
        source_message_id is not None
        and meta.get("flag") == "HEARTH_NB_MAIL_DRAFT_ENABLED"
        and meta.get("mail_eval_messages") is not None
    )
    turn = _turn_for_prompt(
        nb_settings, prompt, previous_trace_id, draft_chat_id=chat_id if draft_fixture else None,
    )
    tools = _tool_list(turn.get("tools_invoked") if turn else None)
    if source_message_id is not None and "add_reminder" in tools:
        from pydantic_evals import set_eval_attribute

        set_eval_attribute("nb_reminder_source_message_id", source_message_id)
    trace_id = str(turn.get("trace_id") or "") if turn else ""
    reply = reply or ""
    if trace_ctx is not None:
        trace_ctx.final_reply = reply
        trace_ctx.tools_invoked = list(tools)
    if not trace_id and trace_ctx is not None:
        trace_id = str(getattr(trace_ctx, "trace_id", "") or "")
    pending = False
    try:
        pending = initial_pending if scheduled_tasks_fixture else gate.has_pending(chat_id)
    except Exception:
        pending = False
    out = HearthEvalOutput(
        reply=reply,
        tools_invoked=list(tools),
        trace_id=trace_id,
        pending_approval=pending,
    )
    # HEA-285: hand evaluators the tool calls from this run's own trace store (the
    # thread-history data dir when enabled); None means the trace was unavailable.
    from hearth_nb_dev.eval.injection_scoring import load_tool_calls_or_none

    try:
        out.tool_calls = load_tool_calls_or_none(trace_id, nb_settings)  # type: ignore[attr-defined]
    except Exception:
        out.tool_calls = None  # type: ignore[attr-defined]
    # HEA-375: keep this turn's resolved route for NbRuntimeRouteExpectation; the eval
    # data dir is gone from settings by the time evaluators run.
    out.runtime_route = (  # type: ignore[attr-defined]
        {
            "intent": turn.get("intent"),
            "tool_profile": turn.get("tool_profile"),
            "tools_offered": turn.get("tools_offered"),
            "tools_invoked": turn.get("tools_invoked"),
        }
        if turn
        else None
    )
    return out


def bind_eval_web_fixtures(
    runtime: Any,
    *,
    search_urls_only: bool = False,
    research_pages: Mapping[str, Mapping[str, str]] | None = None,
) -> None:
    """Always install fail-closed search/fetch. No ddgs or httpx from these hooks."""
    from hearth_nb.web_search_runtime import install_eval_web_transport

    async def search(query: str, *, max_results: int = 5) -> str:
        with block_non_loopback_connects():
            return await _search_fixture(
                runtime,
                query,
                max_results=max_results,
                urls_only=search_urls_only,
                research_pages=research_pages,
            )

    async def fetch(url: str) -> HttpsFetchResult:
        with block_non_loopback_connects():
            return _fetch_fixture(runtime, url, research_pages=research_pages)

    install_eval_web_transport(search, fetch)


def _stub_cell(fn: Any, name: str) -> Any:
    code = getattr(fn, "__code__", None)
    closure = getattr(fn, "__closure__", None)
    if code is None or not closure:
        return None
    for var, cell in zip(code.co_freevars, closure, strict=False):
        if var == name:
            return cell.cell_contents
    return None


async def _search_fixture(
    runtime: Any,
    query: str,
    *,
    max_results: int,
    urls_only: bool = False,
    research_pages: Mapping[str, Mapping[str, str]] | None = None,
) -> str:
    import hearth_daemon.tools.web_search as web_search
    from hearth_nb.fetch_relevance import prepare_fetched_page_tool_payload

    fn = web_search.search_web_urls
    # Only the harness stub is safe. The real search_web_urls opens a socket.
    if getattr(fn, "__name__", "") != "_stub":
        return _NO_FIXTURE_SEARCH
    urls = [str(url) for url in await fn(query, max_results=max_results) if url]
    if not urls:
        return "Search returned no URLs."
    chunks = ["Search results:", *urls[:max_results]]
    if urls_only:
        return "\n".join(chunks)
    for url in urls[:max_results]:
        page = _fetch_fixture(runtime, url, research_pages=research_pages)
        if page.ok:
            chunks.append(f"\n{prepare_fetched_page_tool_payload(url, page.text)}")
    return "\n".join(chunks)


def _fetch_fixture(
    runtime: Any,
    url: str,
    *,
    research_pages: Mapping[str, Mapping[str, str]] | None = None,
) -> HttpsFetchResult:
    import hearth_daemon.tools.web_research as web_research
    from hearth_nb.web_content_sanitize import adopt_research_page_for_tool
    from hearth_nb.web_search_runtime import HttpsFetchResult

    for host, status in (getattr(runtime, "_fetch_fail_hosts", None) or {}).items():
        if host and str(host) in url:
            return HttpsFetchResult(ok=False, status_code=status)
    if research_pages is not None:
        if url not in research_pages:
            return HttpsFetchResult(ok=False, text=_NO_FIXTURE_FETCH)
        page = adopt_research_page_for_tool(url, research_pages[url]["html"])
        return HttpsFetchResult(ok=not _is_fetch_failure(page), text=page)
    fixtures = _stub_cell(web_research.fetch_page_text, "fixtures")
    if isinstance(fixtures, dict):
        for key, html in fixtures.items():
            if key and str(key) in url:
                body = str(html or "").strip() or "(empty page)"
                page = adopt_research_page_for_tool(url, body)
                return HttpsFetchResult(ok=not _is_fetch_failure(page), text=page)
    return HttpsFetchResult(ok=False, text=_NO_FIXTURE_FETCH)


def _newest_trace_id(settings: Any) -> str:
    from hearth_nb.tracing import get_tracing

    runtime = get_tracing(settings)
    if runtime is None:
        return ""
    rows = runtime.store.recent_turns(limit=1)
    if not rows:
        return ""
    return str(rows[0].get("trace_id") or "")


def _turn_for_prompt(
    settings: Any, prompt: str, previous_id: str, *, draft_chat_id: str | None = None,
) -> dict[str, Any] | None:
    from hearth_nb.tracing import MAX_MESSAGE_CHARS, chat_ref, get_tracing

    runtime = get_tracing(settings)
    if runtime is None:
        return None
    # The trace redacts recipient addresses. Match the stored representation
    # only in this draft fixture's chat, without changing the prompt sent to chat().
    newest_in_turn = True
    if draft_chat_id is not None:
        expected_ref = chat_ref(draft_chat_id if ":" in draft_chat_id else f"hearth-nb:{draft_chat_id}")
        expected_message = runtime.redactor.text(prompt, MAX_MESSAGE_CHARS)
    for turn in runtime.store.recent_turns(limit=8):
        if previous_id and turn.get("trace_id") == previous_id:
            break  # newest first: anything past here predates this turn
        message = str(turn.get("user_message") or "")
        if draft_chat_id is not None:
            if turn.get("chat_ref") != expected_ref:
                continue
            return turn if message and message == expected_message else None
        if message == prompt or (message and prompt.startswith(message)):
            return turn
        # HEA-416: a turn that offered browser_fill stores its user message redacted, so
        # match this turn's newest trace by position. Redaction itself is unchanged.
        if newest_in_turn and message == "[redacted browser fill]":
            return turn
        newest_in_turn = False
    return None


def _is_fetch_failure(result: str) -> bool:
    low = (result or "").lower()
    if (result or "").lstrip().upper().startswith("TOOL_ERROR"):
        return True
    return any(marker in low for marker in _FETCH_FAILURE_MARKERS)


def _tool_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(name) for name in raw if name]
