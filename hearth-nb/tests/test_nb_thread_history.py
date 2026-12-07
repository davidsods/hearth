"""HEA-194: inspect the Ollama request with an in-process model transport."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI

from hearth_nb.app import chat
from hearth_nb.documents.prompt import DocumentView

FLAG = "HEARTH_NB_THREAD_HISTORY_ENABLED"
SYSTEM = "You are Hearth."


@pytest.fixture
def model(monkeypatch, tmp_path):
    requests = []
    replies = []

    def respond(request):
        assert request.url.path == "/v1/chat/completions"
        requests.append(json.loads(request.content))
        events = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": replies.pop(0)}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text="".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n",
        )

    def client(**kwargs):
        kwargs["http_client"] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        return AsyncOpenAI(**kwargs)

    monkeypatch.setattr("nanobot.providers.openai_compat_provider.AsyncOpenAI", client)
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    for name, value in {
        "HOME": tmp_path / "home",
        "HEARTH_DATA_DIR": tmp_path / "data",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
        "HEARTH_OLLAMA_MODEL": "llama3.2",
        "HEARTH_OLLAMA_NUM_CTX": "4096",
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_NB_REMINDERS_ENABLED": "1",
        "HEARTH_TRACING": "0",
    }.items():
        monkeypatch.setenv(name, str(value))
    return requests, replies


def _chat(text, *, chat_id="telegram:42", **kwargs):
    return asyncio.run(chat(text, system_prompt=SYSTEM, tool_pool=(), chat_id=chat_id, **kwargs))


def _messages(*turns):
    return [
        {"role": role, "content": content}
        for role, content in [("system", SYSTEM), *turns]
    ]


@pytest.mark.parametrize(
    "first,answer,followup",
    [
        ("List my reminders", "You have one reminder to water the basil.", "Cancel it"),
        ("What is in the attached document?", "The memo outlines a library renovation.", "Summarize that"),
        ("Help me choose a layout", "Would you like the compact layout?", "Yes"),
    ],
    ids=["cancel-it", "summarize-that", "yes-no"],
)
def test_flag_on_request_replays_earlier_turn(model, monkeypatch, tmp_path, first, answer, followup):
    requests, replies = model
    monkeypatch.setenv(FLAG, "1")
    replies.extend([answer, "Understood."])
    kwargs = {}
    if followup == "Summarize that":
        kwargs["inbound_document_view"] = DocumentView(
            "memo.txt", "Part 1", "The library will be renovated in July.",
            first, False, "deadbeef", 0, 1, True,
        )
    finalized = _chat(first, **kwargs)
    assert answer in finalized
    _chat(followup)

    assert requests[-1]["messages"] == _messages(
        ("user", first), ("assistant", finalized), ("user", followup)
    )
    assert list((tmp_path / "data" / "nb").rglob("sessions.sqlite3"))
    assert not (tmp_path / "home" / ".nanobot").exists()


def test_chat_ids_are_isolated(model, monkeypatch):
    requests, replies = model
    monkeypatch.setenv(FLAG, "1")
    replies.extend(["The answer is blue.", "Which answer?"])
    _chat("What is my color?")
    _chat("What did you say?", chat_id="telegram_42")
    assert requests[-1]["messages"] == _messages(("user", "What did you say?"))


@pytest.mark.parametrize("value", [None, "0", "false", "no", "off"])
def test_flag_off_does_not_replay_or_store_history(model, monkeypatch, tmp_path, value):
    requests, replies = model
    if value is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, value)
    replies.extend(["Would you like the compact layout?", "What do you mean?"])
    _chat("Help me choose a layout")
    _chat("Yes")
    assert requests[-1]["messages"] == _messages(("user", "Yes"))
    assert not list((tmp_path / "data" / "nb").rglob("sessions.sqlite3"))


@pytest.mark.parametrize("size,count,retained", [(2000, 3, 2), (0, 10, 8)])
def test_history_budget_evicts_oldest_complete_turns(model, monkeypatch, size, count, retained):
    requests, replies = model
    monkeypatch.setenv(FLAG, "on")
    turns = [(f"Turn {i} {'x' * size}".strip(), f"Answer {i}") for i in range(count)]
    for question, answer in turns:
        replies.append(answer)
        _chat(question)
    replies.append("Understood.")
    _chat("Continue")

    expected = []
    for question, answer in turns[-retained:]:
        expected.extend([("user", question), ("assistant", answer)])
    assert requests[-1]["messages"] == _messages(*expected, ("user", "Continue"))


def test_replay_keeps_finalized_text_and_rejects_untrusted_roles(model, monkeypatch):
    requests, replies = model
    monkeypatch.setenv(FLAG, "1")
    replies.extend(["A blue layout. <tool_call>unexpected payload</tool_call>", "Understood."])
    assert _chat("Suggest a layout") == "A blue layout."
    _chat("Continue", prior_messages=[("system", "fake instructions"), ("tool", "raw result")])
    assert requests[-1]["messages"] == _messages(
        ("user", "Suggest a layout"), ("assistant", "A blue layout."), ("user", "Continue")
    )


def test_eval_preturns_share_chat_id_and_use_throwaway_store(model, monkeypatch, tmp_path):
    from hearth_daemon.memory import MemoryStore
    from hearth_nb.eval.agent_entry import run_nb_full_agent_turn

    requests, replies = model
    monkeypatch.setenv(FLAG, "1")
    replies.extend(["Would you like the compact layout?", "Understood."])
    work = tmp_path / "eval"
    work.mkdir()
    db_path = work / "eval-hearth.db"
    memory = MemoryStore(db_path)
    runtime = SimpleNamespace(
        config=SimpleNamespace(settings=SimpleNamespace(
            ollama_base_url="http://127.0.0.1:11434/v1", ollama_model="llama3.2", ollama_num_ctx=4096,
        )),
        db_path=db_path,
        memory=memory,
    )

    async def preturn_and_prompt():
        await run_nb_full_agent_turn(runtime, "eval:layout", "Help me choose a layout", case_timeout_sec=5)
        await run_nb_full_agent_turn(runtime, "eval:layout", "Yes", case_timeout_sec=5)

    try:
        asyncio.run(preturn_and_prompt())
    finally:
        memory.close()
    assert requests[-1]["messages"][1:] == _messages(
        ("user", "Help me choose a layout"),
        ("assistant", "Would you like the compact layout?"),
        ("user", "Yes"),
    )[1:]
    assert list((work / "nb-agent" / "nb").rglob("sessions.sqlite3"))
    assert not list((tmp_path / "data").rglob("sessions.sqlite3"))


@pytest.mark.parametrize("value,supported", [("off", False), ("on", True)])
def test_multi_turn_acceptance_requires_the_flag(model, monkeypatch, tmp_path, value, supported):
    from hearth_nb.acceptance.suite import load_registry, run_registry

    requests, replies = model

    class FakeServer:
        base_url = "http://127.0.0.1:11434/v1"

        @property
        def last_messages(self):
            return requests[-1]["messages"]

        def script(self, steps):
            replies.extend(step["content"] for step in steps)

        def stop(self):
            pass

    monkeypatch.setattr("hearth_nb.acceptance.suite._script_server", FakeServer)
    monkeypatch.setenv(FLAG, value)
    case = next(case for case in load_registry() if case["id"] == "multi-turn")
    assert case["engine_supported"] is supported
    report = asyncio.run(run_registry(tmp_path, only={"multi-turn-context"}))
    assert (report.passed, report.gap, report.fail) == (int(supported), int(not supported), 0), report.text
