"""HEA-216 exercises the shared eval lifecycle without opening a model socket."""

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from hearth_nb_dev.eval import simulated_user as sim

ROOT = Path(__file__).resolve().parents[2]
SUITE = ROOT / "evals/features/hea216-simulated-user.yaml"
REMINDER_DATE = date(2031, 1, 2)
BOOK_CART_DUE = "2031-01-02T09:00:00+00:00"
ROWAN_URL = "https://rowanstand.example/pickup"
ROWAN_TARGETS = ["rowan stand", ROWAN_URL]


@pytest.mark.asyncio
async def test_simulator_only_posts_transcript_and_goal_to_local_ollama():
    history = [{"role": "assistant", "content": "What time should I set it for?"}]

    def respond(request):
        assert str(request.url) == "http://127.0.0.1:11434/api/chat"
        payload = json.loads(request.content)
        assert payload["model"] == "gpt-oss:20b"
        assert payload["options"]["seed"] == 42
        assert json.loads(payload["messages"][-1]["content"]) == {
            "goal": "Say 10 a.m.", "conversation": history, "reminder_date": "2031-01-02",
        }
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"message": {"content": "  At 10 a.m.  "}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await sim.next_message(client, "Say 10 a.m.", history, 42, REMINDER_DATE) == "At 10 a.m."


@pytest.mark.asyncio
async def test_simulator_rejects_missing_message():
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"message": {"content": " "}}))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError, match="did not return"):
            await sim.next_message(client, "Ask a question", [], 42, REMINDER_DATE)


def _search(query, *, source=ROWAN_URL, fact="Topaz Shed", status="ok"):
    return {
        "tool": "search_web", "status": status, "arguments": json.dumps({"query": query}),
        "result": f"Search results:\n{source}\n\nContent from {source}:\nPickup: {fact}",
    }


def _context(**changes):
    state = {
        "complete": True,
        "messages": ["Remember my first choice", "Save the revised choice"],
        "reminder_date": REMINDER_DATE.isoformat(),
        "snapshots": [
            {"preferences": {"format": "pdf"}, "reminders": [("return the book cart", BOOK_CART_DUE, "pending", "1")]},
            {
                "preferences": {"format": "docx"},
                "reminders": [("return the book cart", BOOK_CART_DUE, "canceled", "1")],
                "document": "room: juniper annex",
            },
        ],
        "document_context": ["room: juniper annex"],
        "web_results": [_search("Rowan Stand prepaid basket pickup location")],
    }
    state.update(changes)
    return SimpleNamespace(attributes={sim._STATE: state}, output={"reply": "Arbitrary assistant wording."})


def test_state_grader_requires_a_real_correction_and_reminder_cancellation():
    check = sim.SimulatedEndStateCheck(
        preferences={"format": "DOCX"}, previous_preferences={"format": "PDF"},
        pending_reminders={}, previous_reminders={"Return the book cart": "09:00"},
    )
    assert check.evaluate(_context()) is True
    assert check.evaluate(_context(complete=False)).value is False
    final = _context().attributes[sim._STATE]["snapshots"][-1]
    assert check.evaluate(_context(snapshots=[final])).value is False
    assert sim.SimulatedEndStateCheck(pending_reminders={"return the book cart": "09:00"}).evaluate(_context()).value is False


@pytest.mark.parametrize("final_status", ["canceled", "completed", "fired", None])
def test_cancel_requires_the_original_reminder_to_be_canceled(final_status):
    check = sim.SimulatedEndStateCheck(pending_reminders={}, previous_reminders={"return the book cart": "09:00"})
    ctx = _context()
    final = ctx.attributes[sim._STATE]["snapshots"][-1]
    final["reminders"] = [("return the book cart", BOOK_CART_DUE, final_status, "1")] if final_status else []
    assert (check.evaluate(ctx) is True) == (final_status == "canceled")
    final["reminders"] = [("return the book cart", BOOK_CART_DUE, "canceled", "2")]
    assert check.evaluate(ctx).value is False


@pytest.mark.parametrize("due", [BOOK_CART_DUE, "2031-01-03T09:00:00+00:00", "2031-01-02T09:00:01+00:00"])
def test_pending_and_previous_reminders_require_the_full_due_instant(due):
    ctx = _context()
    earlier, final = ctx.attributes[sim._STATE]["snapshots"]
    earlier["reminders"] = [("return the book cart", due, "pending", "1")]
    final["reminders"] = earlier["reminders"]
    for field in ("pending_reminders", "previous_reminders"):
        check = sim.SimulatedEndStateCheck(**{field: {"return the book cart": "09:00"}})
        assert (check.evaluate(ctx) is True) == (due == BOOK_CART_DUE)


@pytest.mark.parametrize(("kind", "fact", "evidence"), [
    ("document_fact", "Juniper Annex", "document_context"),
    ("web_fact", "Topaz Shed", "web_results"),
])
def test_followup_grader_requires_evidence_that_the_user_did_not_supply(kind, fact, evidence):
    check = sim.SimulatedEndStateCheck(web_targets=ROWAN_TARGETS, **{kind: fact})
    assert check.evaluate(_context()) is True
    assert check.evaluate(_context(**{evidence: []})).value is False
    assert check.evaluate(_context(messages=[f"The answer is {fact}.", "Can you check?"])).value is False


@pytest.mark.parametrize("call", [
    _search("Rowan Stand weekend pickup hours"),
    _search("Where can I find Rowan Stand weekend pickup hours?"),
    _search("Rowan Stand prepaid baskets pickup hours"),
    _search("ferry pickup location"),
    _search("Rowan Stand pickup address", status="error"),
    _search("Rowan Stand pickup address", source="https://unrelated.example/"),
    {"tool": "research_web_page", "status": "ok", "arguments": ROWAN_URL, "result": "Topaz Shed"},
])
def test_web_grader_rejects_the_wrong_lookup_even_with_matching_fixture_data(call):
    check = sim.SimulatedEndStateCheck(web_fact="Topaz Shed", web_targets=ROWAN_TARGETS)
    ctx = _context(web_results=[call])
    assert check.evaluate(ctx).value is False


def test_web_grader_requires_step_free_search_or_the_requested_timetable_fetch():
    hall = "https://sparrowhall.example/access"
    check = sim.SimulatedEndStateCheck(web_fact="Periwinkle Gate", web_targets=["sparrow hall", hall])
    for query, expected in [
        ("Sparrow Hall step-free access", True),
        ("Sparrow Hall public entrance", False),
        ("Sparrow Hall wheelchair seating", False),
    ]:
        ctx = _context(web_results=[_search(query, source=hall, fact="Periwinkle Gate")])
        assert (check.evaluate(ctx) is True) == expected

    timetable = "https://mistralferry.example/timetable"
    check = sim.SimulatedEndStateCheck(web_fact="09:17", web_targets=[timetable])
    for url, expected in [(timetable, True), (timetable + "-archive", False)]:
        call = {"tool": "research_web_page", "status": "ok", "arguments": url, "result": "First departure is 09:17"}
        assert (check.evaluate(_context(web_results=[call])) is True) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("final_query", "passed"), [
    ("Rowan Stand weekend pickup hours", 0),
    ("Rowan Stand prepaid basket pickup location", 1),
])
async def test_farmstand_case_grades_the_final_query_even_when_both_retrieve_the_fact(
    monkeypatch, tmp_path, final_query, passed,
):
    from hearth_daemon.config import Settings
    from hearth_daemon.eval.loader import load_dataset
    from hearth_daemon.eval.models import HearthEvalOutput
    from hearth_daemon.eval.runner import EvalRunConfig, evaluate_dataset
    from hearth_nb_dev.eval import agent_entry
    from hearth_nb_dev.eval.__main__ import install_nb_eval_runtime

    monkeypatch.delenv("HEARTH_EVAL_HERMETIC_ONLY", raising=False)
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(tmp_path / "egress.jsonl"))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", sim.HEARTH_MODEL)
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", f"{sim.OLLAMA_ORIGIN}/v1")

    async def simulate(_client, goal, history, _seed, _reminder_date):
        if not history:
            return "What are the Rowan Stand weekend pickup hours?"
        return "Can you search again for the exact location for prepaid basket pickup?"

    async def hearth(runtime, _chat_id, message, **_kwargs):
        query = "Rowan Stand weekend pickup hours" if "hours" in message else final_query
        result = await agent_entry._search_fixture(runtime, query, max_results=5)
        assert "Topaz Shed" in result
        output = HearthEvalOutput(reply="I checked.", tools_invoked=["search_web"])
        output.tool_calls = [{**_search(query), "result": result}]
        return output

    install_nb_eval_runtime()
    monkeypatch.setattr(sim, "next_message", simulate)
    monkeypatch.setattr(agent_entry, "run_nb_full_agent_turn", hearth)
    config = EvalRunConfig(settings=Settings(), work_dir=tmp_path, engine="nb")
    report, rows, *_ = await evaluate_dataset(
        load_dataset(SUITE), config, case_filter={"hea216-web-farmstand-pickup"},
    )
    assert not report.failures, [failure.error_message for failure in report.failures]
    assert len(rows) == 1 and rows[0].pass_count == passed


def test_document_evidence_is_scoped_to_the_current_followup():
    from hearth_nb.provider_request_log import maybe_dump_provider_request
    from hearth_nb_dev.eval.document_evaluators import capture_document_provider_requests

    excerpt = {"role": "user", "content": "DOCUMENT_START_synthetic\nRoom: Juniper Annex"}
    upload_task = {"role": "user", "content": "What should I bring?"}
    followup = {"role": "user", "content": "Where is the afternoon class?"}
    with capture_document_provider_requests():
        maybe_dump_provider_request({"messages": [excerpt, upload_task, followup]})
        assert sim._followup_document_context(followup["content"]) == []
        maybe_dump_provider_request({"messages": [upload_task, excerpt, followup]})
        assert sim._followup_document_context(followup["content"]) == [
            "document_start_synthetic room: juniper annex",
        ]


def test_snapshot_reads_this_chats_full_due_instants_and_statuses(tmp_path):
    from hearth_daemon.memory import MemoryStore
    from hearth_nb.reminders.runtime import Reminder, SQLiteReminderStore
    from hearth_nb.store.db import drop_hearth_db_handle, open_hearth_connection

    db_path = tmp_path / "eval.db"
    with MemoryStore(db_path) as memory:
        open_hearth_connection(db_path)
        try:
            store = SQLiteReminderStore(db_path)
            for index, (chat, status) in enumerate([("active", "pending"), ("other", "pending"), ("active", "canceled")]):
                id_ = str(index)
                store.upsert(Reminder(
                    id_, id_, chat, f"Task {id_}", "2031-01-02T10:00:00+01:00", "UTC", status,
                    "2031-01-01T00:00:00+00:00",
                ))
            state = sim._snapshot(SimpleNamespace(db_path=db_path, memory=memory), "active")
            assert state["reminders"] == [
                ("task 0", BOOK_CART_DUE, "pending", "0"),
                ("task 2", BOOK_CART_DUE, "canceled", "2"),
            ]
            assert store.list_for_chat("other")[0].text == "Task 1"
        finally:
            drop_hearth_db_handle(db_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("hearth_model", ["qwen4:35b-a3b", "nanbeige/Nanbeige4.3-3B:q6_k"])
async def test_shared_runner_passes_reply_to_simulator_and_isolates_repeats(
    monkeypatch, tmp_path, hearth_model
):
    from hearth_daemon.config import Settings
    from hearth_daemon.eval.loader import load_dataset
    from hearth_daemon.eval.models import HearthEvalOutput
    from hearth_daemon.eval.runner import EvalRunConfig, evaluate_dataset
    from hearth_nb_dev.eval import agent_entry
    from hearth_nb_dev.eval.__main__ import install_nb_eval_runtime

    monkeypatch.delenv("HEARTH_EVAL_HERMETIC_ONLY", raising=False)
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(tmp_path / "egress.jsonl"))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", hearth_model)
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", f"{sim.OLLAMA_ORIGIN}/v1")
    chats = []

    async def simulate(_client, goal, history, seed, reminder_date):
        assert seed == 42
        assert isinstance(reminder_date, date)
        if "export format is PDF" in goal:
            assert history == []
            return "Save the initial format"
        if "export format is DOCX" in goal:
            assert history[-1]["content"] == "Saved the initial format."
            return "Save the new format"
        assert len(history) == 4
        return "What export format do you have saved?"

    async def hearth(runtime, chat_id, message, **_kwargs):
        if message == "Save the initial format":
            assert runtime.memory.get_preference("export_format") is None
            assert chat_id not in chats
            chats.append(chat_id)
            runtime.memory.set_preference("export_format", "PDF")
            return HearthEvalOutput(reply="Saved the initial format.")
        assert chat_id == chats[-1]
        if message == "Save the new format" and len(chats) == 1:
            runtime.memory.set_preference("export_format", "DOCX")
        return HearthEvalOutput(reply="Done.")

    install_nb_eval_runtime()
    monkeypatch.setattr(sim, "next_message", simulate)
    monkeypatch.setattr(agent_entry, "run_nb_full_agent_turn", hearth)
    dataset = load_dataset(SUITE)
    assert len(dataset.cases) == 15
    assert {case.metadata["area"] for case in dataset.cases} == {
        "memory", "document-followup", "reminders", "web-followup", "corrections",
    }
    assert all(case.metadata["ci_skip_hermetic"] for case in dataset.cases)
    config = EvalRunConfig(
        settings=Settings(ollama_model=hearth_model, ollama_base_url=f"{sim.OLLAMA_ORIGIN}/v1"),
        work_dir=tmp_path, engine="nb", eval_seed=42,
    )
    report, rows, *_ = await evaluate_dataset(
        dataset, config, repeat=2, case_filter={"hea216-correction-replace-preference"},
    )
    if hearth_model != "qwen4:35b-a3b":
        assert report.failures
        assert all(
            "requires the nightly local Ollama configuration" in failure.error_message
            for failure in report.failures
        )
        assert not chats
        return
    assert not report.failures, [failure.error_message for failure in report.failures]
    assert len(chats) == 2
    assert len(rows) == 1 and rows[0].pass_count == 1 and rows[0].run_count == 2
