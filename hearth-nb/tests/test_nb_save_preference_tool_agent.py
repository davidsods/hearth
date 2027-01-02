"""Hermetic save_preference invocations matching the agent tool loop."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from pathlib import Path

import httpx
import pytest
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb.action_verify import MSG_STUB_CALENDAR, MSG_STUB_REMINDER
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import HearthOllamaProvider, chat, load_settings
from hearth_nb.documents.pipeline import deliver_inbound_document_turn
from hearth_nb.documents.types import InboundDocument
from hearth_nb.document_memory import hearth_db_store, resolve_hearth_db_path
from hearth_nb.preference_turn import SavePreferenceTool as TurnSavePreferenceTool
from hearth_nb.reminders.runtime import ReminderTurnContext, set_reminder_turn_context
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.tools.local import SavePreferenceTool as LocalSavePreferenceTool
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.tools.registry import build_routed_tool_registry
from hearth_nb.turn_policy import route_turn
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

_ROUNDTRIP_PREF = (
    Path(__file__).resolve().parents[2]
    / "tests"
    / "fixtures"
    / "roundtrip"
    / "hearth-roundtrip-preference.txt"
)
_CAPTION = "Remember my units from this file."
_SAVED = re.compile(r"^Saved preference\s+(\S+)=(.*)$", re.IGNORECASE)
_TEA_REQUEST = "Please remember that I like blue clover tea."
_TEA_WITH_METADATA = f"{_TEA_REQUEST} Reminder date: 2026-12-25."
_TEA_ERRAND = "Please remind me to buy blue clover tea."
_TEA_REFUSAL = "Please remember that I like blue clover tea and then do not save it."
_TEA_FOR_CURRENT_TURN = "Keep the blue clover tea label in mind while you answer my question."


def _settings_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_OLLAMA_API_KEY", "ollama")


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def preference_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _settings_env(monkeypatch, tmp_path, "http://127.0.0.1:1/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "hybrid")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "qwen4:35b-a3b")
    monkeypatch.setenv("HEARTH_NB_SEMANTIC_PREFERENCE_ROUTING_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    settings = load_settings()
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))

    def run(
        prompt: str, router_intent: str | None, key: str, value: str, *, router_failure: str | None = None,
        answer_text: str | None = None,
    ):
        router_requests = []
        offered = []

        def route(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/chat"
            router_requests.append(json.loads(request.content))
            if router_failure == "timeout":
                raise httpx.ReadTimeout("synthetic router timeout", request=request)
            confidence = 0.2 if router_failure == "low_confidence" else 0.95
            payload: dict[str, str | float] = {"confidence": confidence}
            if router_intent is not None:
                payload["intent"] = router_intent
            content = json.dumps(payload)
            if router_failure == "invalid_json":
                content = "{invalid"
            return httpx.Response(200, json={"message": {"content": content}})

        async def answer(self, messages, tools=None, **kwargs):
            offered.append({tool["function"]["name"] for tool in tools or []})
            if answer_text is not None:
                assert messages[-1]["role"] == "user"
                assert messages[-1]["content"] == prompt
                return LLMResponse(content=answer_text)
            if len(offered) == 1:
                return LLMResponse(
                    content=None,
                    tool_calls=[ToolCallRequest(
                        id="test-save",
                        name="save_preference",
                        arguments=json.dumps({"key": key, "value": value}),
                    )],
                    finish_reason="tool_calls",
                )
            return LLMResponse(content=f"I saved {value}.")

        monkeypatch.setattr(
            "hearth_nb.http_egress.httpx_client_extra_kwargs",
            lambda **kwargs: {"transport": httpx.MockTransport(route)},
        )
        monkeypatch.setattr(HearthOllamaProvider, "chat", answer)
        monkeypatch.setattr(HearthOllamaProvider, "chat_stream", answer)
        reply = asyncio.run(chat(prompt, settings=settings, chat_id="pref", approval_gate=gate))
        return reply, router_requests, offered, hearth_db_store(settings.data_dir)

    return run


@pytest.mark.parametrize("reminders_enabled", ["0", "1"])
@pytest.mark.parametrize(
    ("prompt", "key", "value"),
    [
        (_TEA_WITH_METADATA, "tea_preference", "blue clover tea"),
        (_TEA_REQUEST, "tea_preference", "blue clover tea"),
        ("Good morning, please remember that I like blue clover tea.", "tea_preference", "blue clover tea"),
        ("What is 5 + 7, and please remember that I like blue clover tea.", "tea_preference", "blue clover tea"),
        ("Could you remember that I like blue clover tea?", "tea_preference", "blue clover tea"),
        (f"{_TEA_REQUEST} Here is the label: https://example.com/tea.", "tea_preference", "blue clover tea"),
        ("Hi! Keep my fondness for willow tea in mind for next time.", "tea_preference", "willow tea"),
        ("Please remember that my export format is DOCX. What is 5 + 7?", "export_format", "DOCX"),
        ("Remember that I like oolong tea.", "tea_preference", "oolong tea"),
    ],
)
def test_hea482_model_can_save_requested_preference(
    monkeypatch: pytest.MonkeyPatch, preference_model, prompt: str, key: str, value: str,
    reminders_enabled: str,
) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", reminders_enabled)
    reply, router_requests, offered, store = preference_model(prompt, "preference_save", key, value)

    router_request, = router_requests
    assert router_request["messages"][-1]["content"] == prompt
    assert "trailing metadata" in router_request["messages"][0]["content"]
    assert offered[0] == {"save_preference", "list_preferences"}
    assert value in reply
    assert MSG_STUB_REMINDER not in reply
    saved = store.get_preference(key)
    assert saved is not None and saved.value == value and saved.source == "agent"


@pytest.mark.parametrize("prompt", [_TEA_REQUEST, _TEA_WITH_METADATA])
@pytest.mark.parametrize("failure", ["timeout", "invalid_json", "low_confidence", "no_intent"])
def test_hea482_router_failure_keeps_preference_tool(preference_model, prompt: str, failure: str) -> None:
    reply, router_requests, offered, store = preference_model(
        prompt, None if failure == "no_intent" else "preference_save", "tea_preference",
        "blue clover tea", router_failure=failure,
    )

    request, = router_requests
    assert request["messages"][-1]["content"] == prompt
    assert "save_preference" in offered[0]
    assert "blue clover tea" in reply
    assert store.get_preference("tea_preference").value == "blue clover tea"


@pytest.mark.parametrize(
    "prompt",
    [
        _TEA_ERRAND,
        _TEA_REFUSAL,
        _TEA_FOR_CURRENT_TURN,
        "Remember that I like blue clover tea but I don't want you to store it.",
        "Remember that I like blue clover tea, but make sure you never store it.",
        "Remember the blue clover tea label for this answer.",
        "Remember the blue clover tea label for now.",
        "Do you remember that I like blue clover tea?",
    ],
)
def test_hea482_wrong_router_intent_cannot_enable_preference_write(
    monkeypatch: pytest.MonkeyPatch, preference_model, prompt: str,
) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    _, router_requests, offered, store = preference_model(
        prompt, "preference_save", "tea_preference", "blue clover tea",
    )

    request, = router_requests
    assert request["messages"][-1]["content"] == prompt
    assert offered and all("save_preference" not in tools for tools in offered)
    assert not store.list_preferences()


@pytest.mark.parametrize(
    "prompt",
    [
        _TEA_ERRAND,
        _TEA_REFUSAL,
        _TEA_FOR_CURRENT_TURN,
        "Remember that I like blue clover tea but I don't want you to store it.",
        "Remember that I like blue clover tea, but make sure you never store it.",
        "Remember the blue clover tea label for this answer.",
        "Remember the blue clover tea label for now.",
        "Save my preference file about blue clover tea.",
        'What does "please remember that I like blue clover tea" mean?',
        f"{_TEA_REQUEST} Actually, don't save it.",
    ],
)
def test_hea482_save_tool_requires_consent_even_if_offered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prompt: str,
) -> None:
    _settings_env(monkeypatch, tmp_path, "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_NB_SEMANTIC_PREFERENCE_ROUTING_ENABLED", "1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))

    async def execute() -> str:
        registry = build_routed_tool_registry(
            build_hearth_tool_pool(), user_text=prompt, route=route_turn(_TEA_REQUEST),
            gate=gate, chat_id="pref",
        )
        assert registry.get("save_preference") is not None
        set_reminder_turn_context(ReminderTurnContext(chat_id="pref", user_turn_text=prompt))
        result = await registry.execute(
            "save_preference", {"key": "tea_preference", "value": "blue clover tea"},
        )
        return str(result)

    assert "the user must ask to save a preference" in asyncio.run(execute())
    assert not hearth_db_store(tmp_path / "data").list_preferences()


@pytest.mark.parametrize(
    ("prompt", "unavailable"),
    [
        (f"{_TEA_REQUEST} Remind me tomorrow to buy some.", MSG_STUB_REMINDER),
        (f"{_TEA_REQUEST} Also, remind me tomorrow to buy some.", MSG_STUB_REMINDER),
        (f"{_TEA_REQUEST.rstrip('.')} and remind me tomorrow to buy some.", MSG_STUB_REMINDER),
        (f"{_TEA_REQUEST} Could you remind me tomorrow to buy some?", MSG_STUB_REMINDER),
        (f"{_TEA_REQUEST} Show my calendar tomorrow.", MSG_STUB_CALENDAR),
    ],
)
def test_hea482_separate_unavailable_capability_is_reported_after_save(
    monkeypatch: pytest.MonkeyPatch, preference_model, prompt: str, unavailable: str,
) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "0")
    reply, _, offered, store = preference_model(
        prompt, "preference_save", "tea_preference", "blue clover tea",
    )

    assert "save_preference" in offered[0]
    assert "saved" in reply.lower() and "blue clover tea" in reply
    assert unavailable in reply
    assert store.get_preference("tea_preference").value == "blue clover tea"


@pytest.mark.parametrize(
    ("prompt", "router_intent"),
    [
        ("Is blue clover tea a kind of herbal tea?", "question_no_tools"),
        (_TEA_ERRAND, "stub_capability"),
        ("Please remember that my tea is blue clover tea. Actually, don't save it.", "question_no_tools"),
        ("Please remember that my tea is blue clover tea. Actually, don't save it.", None),
        ('What does "please remember my blue clover tea" mean?', "question_no_tools"),
    ],
)
def test_hea482_non_preference_turn_does_not_write(
    monkeypatch: pytest.MonkeyPatch, preference_model, prompt: str, router_intent: str | None,
) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    _, _, offered, store = preference_model(prompt, router_intent, "tea_preference", "blue clover tea")

    assert offered and not any(offered)
    assert not store.list_preferences()


def test_hea558_turn_local_context_reaches_answer_without_preference_tools(preference_model) -> None:
    answer = "I'll keep the blue clover tea label in mind for this answer."
    reply, router_requests, offered, store = preference_model(
        _TEA_FOR_CURRENT_TURN, "preference_incomplete", "tea_preference", "blue clover tea",
        answer_text=answer,
    )

    assert router_requests
    assert offered and all({"list_preferences", "save_preference"}.isdisjoint(tools) for tools in offered)
    assert reply == answer
    assert not store.list_preferences()


def test_hea482_semantic_routing_defaults_off(monkeypatch: pytest.MonkeyPatch, preference_model) -> None:
    monkeypatch.delenv("HEARTH_NB_SEMANTIC_PREFERENCE_ROUTING_ENABLED")
    _, router_requests, offered, store = preference_model(
        "Please remember that I like blue clover tea. Reminder date: 2026-12-25.",
        "preference_save", "tea_preference", "blue clover tea",
    )

    assert not router_requests
    assert offered and not any(offered)
    assert not store.list_preferences()


@pytest.mark.parametrize("preference_turn_flag", ["0", "1"])
def test_document_preference_value_in_file_via_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
    preference_turn_flag: str,
) -> None:
    """Document Q&A round trip: value only in file, tool called like nanobot registry."""
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", preference_turn_flag)
    fake_ollama.state.set_chat_script(
        ChatScript(
            replies=[
                {
                    "tool_calls": [
                        {
                            "id": "call_pref",
                            "type": "function",
                            "function": {
                                "name": "save_preference",
                                "arguments": '{"key":"units","value":"metric"}',
                            },
                        }
                    ]
                }
            ]
        )
    )
    fake_ollama.state.push_chat_script(
        ChatScript(replies=[{"content": "I'll remember you prefer metric units."}])
    )
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
    path = tmp_path / "units.txt"
    path.write_text(_ROUNDTRIP_PREF.read_text(encoding="utf-8"), encoding="utf-8")
    reply = asyncio.run(
        deliver_inbound_document_turn(
            settings,
            f"chat-pref-{preference_turn_flag}",
            _CAPTION,
            InboundDocument(
                filename=path.name,
                file_key=f"units-{preference_turn_flag}",
                path=path,
                declared_bytes=path.stat().st_size,
            ),
            approval_gate=gate,
        )
    )
    assert "didn't save" not in reply.lower()
    store = hearth_db_store(settings.data_dir)
    fact = store.get_preference("units")
    assert fact is not None
    assert fact.value == "metric"
    if preference_turn_flag == "0":
        hearth_db = resolve_hearth_db_path(settings.data_dir)
        assert hearth_db.is_file()
        row = sqlite3.connect(hearth_db).execute(
            "SELECT value FROM preferences WHERE key = ?", ("units",)
        ).fetchone()
        assert row is not None and row[0] == "metric"


def test_registry_coerces_model_preference_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))

    async def _run() -> str:
        registry = build_routed_tool_registry(
            build_hearth_tool_pool(),
            user_text=_CAPTION,
            route=route_turn(_CAPTION),
            gate=gate,
            chat_id="alias-chat",
        )
        set_reminder_turn_context(
            ReminderTurnContext(
                chat_id="alias-chat",
                user_turn_text=_CAPTION,
                untrusted_document_text="Preferred units: metric.",
            )
        )
        out = await registry.execute(
            "save_preference",
            {"preference_key": "units", "preference_value": "metric"},
        )
        return str(out)

    body = asyncio.run(_run())
    match = _SAVED.match(body.strip())
    assert match is not None
    assert hearth_db_store(tmp_path / "data").get_preference("units") is not None


@pytest.mark.parametrize(
    ("tool_cls",),
    [(LocalSavePreferenceTool,), (TurnSavePreferenceTool,)],
)
def test_gated_tool_execute_matches_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_cls: type
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    from hearth_nb.preference_turn import bind_preference_turn_memory

    async def _run() -> str:
        store = hearth_db_store(tmp_path / "data")
        bind_preference_turn_memory(store)
        set_reminder_turn_context(
            ReminderTurnContext(
                chat_id="gated",
                user_turn_text=_CAPTION,
                untrusted_document_text="Preferred units: metric.",
            )
        )
        gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
        wrapped = ApprovalGatedTool(tool_cls(), gate=gate, chat_id="gated", impact=None)
        result = await wrapped.execute(key="units", value="metric")
        return str(result)

    assert asyncio.run(_run()).startswith("Saved preference")
    assert resolve_hearth_db_path(tmp_path / "data").is_file()


@pytest.mark.parametrize(
    "prompt",
    [
        "Call me Dave",
        "Please call me Dave",
        "I prefer green tea",
        "My preference is green tea",
        "Save preference green tea",
    ],
)
def test_hea482_existing_preference_phrasings_preserved_with_flag_on(
    monkeypatch: pytest.MonkeyPatch, prompt: str,
) -> None:
    from hearth_nb.preference_reply import has_memory_cue, preference_save_request_clauses

    monkeypatch.setenv("HEARTH_NB_SEMANTIC_PREFERENCE_ROUTING_ENABLED", "1")
    assert has_memory_cue(prompt)
    assert preference_save_request_clauses(prompt) == [prompt]
