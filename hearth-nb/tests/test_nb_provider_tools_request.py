"""Default chat() puts the expected tools on the Ollama /v1 body (HEA-166)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from hearth_nb.app import chat
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _boot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
    monkeypatch.delenv("HEARTH_NB_DUMP_PROVIDER_REQUEST", raising=False)
    for name in (
        "HEARTH_NB_REMINDERS_ENABLED",
        "HEARTH_NB_SKILLS_ENABLED",
        "HEARTH_NB_GATED_SEND_ENABLED",
        "HEARTH_NB_FILE_SEARCH_ENABLED",
        "HEARTH_NB_EVERYDAY_ENABLED",
        "HEARTH_NB_LISTS_ENABLED",
        "HEARTH_WEB_RESEARCH_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)


def _names(body: dict) -> list[str]:
    tools = body.get("tools") or []
    found: list[str] = []
    for tool in tools:
        assert tool.get("type") == "function"
        fn = tool.get("function") or {}
        assert isinstance(fn.get("name"), str)
        assert isinstance(fn.get("parameters"), dict)
        found.append(fn["name"])
    return found


def _system(body: dict) -> str:
    for message in body.get("messages") or []:
        if message.get("role") == "system":
            return str(message.get("content") or "")
    return ""


def _chat(prompt: str) -> None:
    asyncio.run(chat(prompt))


def test_web_turn_sends_search_and_research(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    # HEA-375: hybrid re-checks web turns with the model router; script its answer.
    fake_ollama.state.intent_router_json = json.dumps({"intent": "web_research", "confidence": 0.9})
    _boot(monkeypatch, tmp_path, fake_ollama.base_url)
    _chat("Search the web for Paris weather")
    body = fake_ollama.state.chat_requests[0]
    assert sorted(_names(body)) == ["research_web_page", "search_web"]
    system = _system(body)
    assert "search_web" in system
    assert "research_web_page" in system


def test_cancel_reminder_when_flag_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    _boot(monkeypatch, tmp_path, fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    reply = asyncio.run(
        chat("Cancel the reminder about the dentist", chat_id="tools-cancel")
    )
    assert fake_ollama.state.chat_requests == []
    assert "yes" in reply.lower() or "couldn't find" in reply.lower()


def test_skill_tools_when_flag_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    _boot(monkeypatch, tmp_path, fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_NB_SKILLS_ENABLED", "1")
    _chat("List skills enabled on this Mac")
    names = _names(fake_ollama.state.chat_requests[0])
    assert sorted(names) == ["invoke_skill", "list_skills", "propose_skill"]
    assert "list_skills" in _system(fake_ollama.state.chat_requests[0])


def test_gated_send_when_flag_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    _boot(monkeypatch, tmp_path, fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_NB_GATED_SEND_ENABLED", "1")
    _chat("Send a message to Sam: hello")
    assert sorted(_names(fake_ollama.state.chat_requests[0])) == ["send_outbound_message"]
    _chat("Email Sam the notes")
    assert "tools" not in fake_ollama.state.chat_requests[-1]


def test_preference_and_file_turns_match_daemon_allowlists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    _boot(monkeypatch, tmp_path, fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_NB_FILE_SEARCH_ENABLED", "1")
    _chat("Remember that my favorite color is green")
    assert sorted(_names(fake_ollama.state.chat_requests[-1])) == [
        "list_preferences",
        "save_preference",
    ]
    _chat("Find my file named budget.csv")
    assert _names(fake_ollama.state.chat_requests[-1]) == ["search_local_files"]


def test_everyday_tools_when_flag_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    _boot(monkeypatch, tmp_path, fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_NB_EVERYDAY_ENABLED", "1")
    _chat("What is 17 * 23?")
    assert fake_ollama.state.chat_requests == []


def test_smoke_everyday_math_offers_everyday_compute_when_preturn_skips(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    """If pre-turn does not resolve, the model request must still advertise everyday_compute (HEA-251)."""
    _boot(monkeypatch, tmp_path, fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_NB_EVERYDAY_ENABLED", "1")
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "17 * 23 = 391"}]))

    monkeypatch.setattr("hearth_nb.everyday_turn.try_resolve_everyday", lambda *_a, **_k: None)
    _chat("What is 17 * 23?")
    assert fake_ollama.state.chat_requests, "everyday route should reach the model when pre-turn skips"
    assert _names(fake_ollama.state.chat_requests[0]) == ["everyday_compute"]


def test_factual_turn_still_omits_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    _boot(monkeypatch, tmp_path, fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SKILLS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_GATED_SEND_ENABLED", "1")
    _chat("What is the capital of France?")
    body = fake_ollama.state.chat_requests[0]
    assert "tools" not in body
    assert "(none this turn)" in _system(body)


def test_provider_dump_writes_tools_and_redacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    _boot(monkeypatch, tmp_path, fake_ollama.base_url)
    dump = tmp_path / "provider.jsonl"
    # HEA-375: hybrid re-checks web turns with the model router; script its answer.
    fake_ollama.state.intent_router_json = json.dumps({"intent": "web_research", "confidence": 0.9})
    monkeypatch.setenv("HEARTH_NB_DUMP_PROVIDER_REQUEST", str(dump))
    _chat("Search the web for Paris weather")
    row = json.loads(dump.read_text(encoding="utf-8").splitlines()[0])
    assert sorted(t["function"]["name"] for t in row["tools"]) == [
        "research_web_page",
        "search_web",
    ]
    assert "search_web" in row["messages"][0]["content"]
    blob = dump.read_text(encoding="utf-8")
    assert "api_key" not in blob
    assert "authorization" not in blob.lower()


def test_provider_dump_refuses_nanobot_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.provider_request_log import maybe_dump_provider_request

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    banned = home / ".nanobot" / "dump.jsonl"
    monkeypatch.setenv("HEARTH_NB_DUMP_PROVIDER_REQUEST", str(banned))
    maybe_dump_provider_request({"tools": [{"type": "function"}], "api_key": "secret"})
    assert not banned.exists()
