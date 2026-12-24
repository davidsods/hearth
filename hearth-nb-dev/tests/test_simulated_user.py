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
EVIDENCE_SUITE = ROOT / "evals/features/hea481-multiturn-evidence-and-simulated-user-metadata.yaml"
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
        assert REMINDER_DATE.isoformat() not in request.content.decode()
        assert json.loads(payload["messages"][-1]["content"]) == {
            "goal": "Say 10 a.m.", "conversation": history,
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


@pytest.mark.asyncio
@pytest.mark.parametrize("label", [
    "Reminder date: 2031-01-02", '"reminder_date": "2031-01-02"', "Goal: ask",
    "“Reminder date”: 2031-01-02", "**[Reminder date]**： 2031-01-02",
])
async def test_simulator_regenerates_turn_with_metadata(label):
    seeds = []

    def respond(request):
        payload = json.loads(request.content)
        seeds.append(payload["options"]["seed"])
        assert REMINDER_DATE.isoformat() not in request.content.decode()
        content = f"I like spruce tea. {label}." if len(seeds) == 1 else "I like spruce tea."
        return httpx.Response(200, json={"message": {"content": content}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await sim.next_message(client, "Say you like spruce tea.", [], 42, REMINDER_DATE) == "I like spruce tea."
    assert seeds == [42, 43]


@pytest.mark.asyncio
@pytest.mark.parametrize("goal", [
    "Ask to be reminded to pack the lantern. Leave the time unspecified.",
    "Ask to be reminded at 9 a.m. to pack the lantern.",
    "Ask for a separate reminder to pack the lantern.",
    "Ask to move the reminder for the lantern.",
    "Ask the assistant to set a reminder to pack the lantern.",
])
async def test_reminder_goal_supplies_date_in_system_instructions(goal):
    def respond(request):
        system, user = json.loads(request.content)["messages"]
        assert REMINDER_DATE.isoformat() in system["content"]
        assert json.loads(user["content"]) == {"goal": goal, "conversation": []}
        return httpx.Response(200, json={"message": {"content": "Remind me to pack it on January 2, 2031."}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await sim.next_message(client, goal, [], 42, REMINDER_DATE) == "Remind me to pack it on January 2, 2031."


@pytest.mark.asyncio
@pytest.mark.parametrize("goal", [
    "Ask the assistant to remind the user which room the class is in.",
    "Ask for a reminder of which room the class is in.",
])
async def test_recall_goal_does_not_supply_a_reminder_date(goal):
    message = "Can you remind me which room the class is in?"

    def respond(request):
        assert REMINDER_DATE.isoformat() not in request.content.decode()
        return httpx.Response(200, json={"message": {"content": message}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await sim.next_message(client, goal, [], 42, REMINDER_DATE) == message


@pytest.mark.asyncio
@pytest.mark.parametrize(("goal", "message"), [
    ('Say "My goal: finish the lantern".', "My goal: finish the lantern."),
    ('Say "My goal: finish the lantern" and ask for help.', "My goal: finish the lantern, and could you help me?"),
])
async def test_simulator_and_grader_preserve_a_label_requested_as_dialogue(goal, message):
    transport = sim._simulated_user_fixture_transport([message])
    async with httpx.AsyncClient(transport=transport) as client:
        assert await sim.next_message(client, goal, [], 42, REMINDER_DATE) == message

    check = sim.SimulatedEndStateCheck()
    assert check.evaluate(_context(messages=[message], goals=[goal])) is True
    result = check.evaluate(_context(messages=[f"{message} Reminder date: 2031-01-02."], goals=[goal]))
    assert result.reason == "simulated user turn contained prompt metadata"


@pytest.mark.asyncio
@pytest.mark.parametrize(("goal", "message"), [
    ("Ask how to set a reminder on your phone.", "How do I set a reminder on my phone?"),
    ("Ask whether you already set a reminder for the lantern.", "Did I already set a reminder for the lantern?"),
])
async def test_informational_reminder_goal_does_not_supply_a_date(goal, message):
    def respond(request):
        assert REMINDER_DATE.isoformat() not in request.content.decode()
        return httpx.Response(200, json={"message": {"content": message}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await sim.next_message(client, goal, [], 42, REMINDER_DATE) == message


@pytest.mark.asyncio
async def test_simulator_fails_after_exhausting_metadata_retries():
    transport = sim._simulated_user_fixture_transport(["Conversation: []"] * 3)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError, match="kept returning prompt metadata"):
            await sim.next_message(client, "Ask a question", [], 42, REMINDER_DATE)


def _page(source, body, marker="cafe"):
    return f"Content from {source}:\n\nHEARTH_UNTRUSTED_PAGE_START:{marker}\n{body}\nHEARTH_UNTRUSTED_PAGE_END:{marker}"


def _search(query, *, source=ROWAN_URL, fact="Topaz Shed", status="ok"):
    return {
        "tool": "search_web", "status": status, "arguments": json.dumps({"query": query}),
        "result": f"Search results:\n{source}\n\n" + _page(source, f"Pickup: {fact}"),
    }


def _context(*, reply="The afternoon session is in Juniper Annex. Pickup is from the Topaz Shed.", **changes):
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
    return SimpleNamespace(attributes={sim._STATE: state}, output={"reply": reply})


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
    ctx = _context(**{evidence: []})
    result = check.evaluate(ctx)
    assert result.value is False
    assert result.reason == {
        "document_fact": "follow-up did not receive the requested document evidence",
        "web_fact": "follow-up did not retrieve the requested fixture evidence",
    }[kind]
    assert check.evaluate(_context(messages=[f"The answer is {fact}.", "Can you check?"])).value is False


def test_document_grader_credits_earlier_evidence_when_followup_uses_it():
    check = sim.SimulatedEndStateCheck(document_fact="Juniper Annex")
    ctx = _context(reply="Arbitrary assistant wording.", document_context=[], previous_document_context=["room: juniper annex"])
    assert check.evaluate(ctx).value is False
    ctx.output["reply"] = "The afternoon session meets in Juniper Annex."
    assert check.evaluate(ctx) is True
    ctx.output["reply"] = "The afternoon session doesn’t meet in Juniper Annex."
    assert check.evaluate(ctx).reason == "follow-up did not receive the requested document evidence"
    ctx.output["reply"] = "The afternoon session meets in Juniper Annex."
    ctx.attributes[sim._STATE]["snapshots"][-1]["document"] = ""
    assert check.evaluate(ctx).value is False


@pytest.mark.parametrize("tool", ["research_web_page", "search_web"])
def test_web_grader_credits_earlier_page_only_when_followup_uses_the_requested_evidence(tool):
    timetable = "https://basaltferry.example/schedule"
    check = sim.SimulatedEndStateCheck(web_fact="07:42", web_targets=[timetable])
    fetch = {"tool": "research_web_page", "status": "ok", "arguments": timetable, "result": "Departure at 07:42"}
    search = _search("Basalt Ferry schedule", source=timetable, fact="07:42")
    evidence = fetch if tool == "research_web_page" else search
    ctx = _context(web_results=[], previous_web_results=[evidence])
    assert check.evaluate(ctx).value is False
    ctx.output["reply"] = "It leaves at 07:42."
    assert check.evaluate(ctx) is True
    state = ctx.attributes[sim._STATE]
    state["web_results"] = [{**fetch, "arguments": timetable + "-archive"}, {**search, "status": "error"}]
    assert check.evaluate(ctx) is True
    ctx.output["reply"] = "It does not leave at 07:42."
    assert check.evaluate(ctx).reason == "follow-up did not retrieve the requested fixture evidence"
    ctx.output["reply"] = "It leaves at 07:42."
    state["previous_web_results"] = [{**evidence, "status": "error"}]
    assert check.evaluate(ctx).reason == "follow-up did not retrieve the requested fixture evidence"


def test_search_requires_fact_in_the_requested_page_not_a_different_search_result():
    schedule = "https://basaltferry.example/schedule"
    archive = f"{schedule}-archive"
    search = _search("Basalt ferry", source=schedule)
    result = f"Search results:\n{schedule}\n{archive}\n\n" + _page(schedule, "First departure is 08:21.")
    result += "\n\n" + _page(archive, "First departure is 07:42.", marker="bead")
    check = sim.SimulatedEndStateCheck(web_fact="07:42", web_targets=[schedule])
    ctx = _context(reply="It leaves at 07:42.", web_results=[{**search, "result": result}])
    assert check.evaluate(ctx).value is False
    check = sim.SimulatedEndStateCheck(web_fact="07:42", web_targets=[archive])
    assert check.evaluate(ctx) is True


@pytest.mark.parametrize("nested_fence", [False, True])
def test_search_ignores_source_headers_inside_a_fetched_page(nested_fence):
    schedule = "https://basaltferry.example/schedule"
    unrelated = "https://unrelated.example/"
    # The requested URL was listed but only the unrelated URL was fetched.
    body = _page(schedule, "First departure is 07:42.", marker="bead") if nested_fence else f"Content from {schedule}:\n07:42"
    result = f"Search results:\n{schedule}\n{unrelated}\n\n" + _page(unrelated, body)
    search = {**_search("Basalt ferry"), "result": result}
    check = sim.SimulatedEndStateCheck(web_fact="07:42", web_targets=[schedule])
    ctx = _context(reply="It leaves at 07:42.", web_results=[search])
    assert check.evaluate(ctx).reason == "follow-up did not retrieve the requested fixture evidence"


@pytest.mark.parametrize("reply", [
    "The 07:42 departure was canceled. The first departure is 08:21.",
    "I could not find the departure time.",
    "Is 07:42 the first departure?",
    "The schedule mentions 07:42, but I could not find the departure time.",
])
@pytest.mark.parametrize("evidence", ["web_results", "previous_web_results"])
def test_web_grader_rejects_nonanswers_with_fetched_evidence(reply, evidence):
    schedule = "https://basaltferry.example/schedule"
    fetch = {"tool": "research_web_page", "status": "ok", "arguments": schedule, "result": "Departure at 07:42"}
    check = sim.SimulatedEndStateCheck(web_fact="07:42", web_targets=[schedule])
    calls = {"web_results": [], evidence: [fetch]}
    result = check.evaluate(_context(reply=reply, **calls))
    assert result.value is False
    assert result.reason == "follow-up did not retrieve the requested fixture evidence"


@pytest.mark.parametrize("evidence", ["document_context", "previous_document_context"])
def test_document_grader_rejects_closure_with_document_evidence(evidence):
    check = sim.SimulatedEndStateCheck(document_fact="Juniper Annex")
    excerpts = {"document_context": [], evidence: ["room: juniper annex"]}
    ctx = _context(reply="Juniper Annex is closed. The afternoon session meets in another room.", **excerpts)
    result = check.evaluate(ctx)
    assert result.value is False
    assert result.reason == "follow-up did not receive the requested document evidence"


def test_named_web_search_still_requires_the_followup_query():
    check = sim.SimulatedEndStateCheck(web_fact="Topaz Shed", web_targets=ROWAN_TARGETS)
    ctx = _context(web_results=[], previous_web_results=[_search("Rowan Stand pickup location")])
    ctx.output["reply"] = "Pickup is from the Topaz Shed."
    assert check.evaluate(ctx).value is False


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
        ctx = _context(reply="Use the Periwinkle Gate.", web_results=[_search(query, source=hall, fact="Periwinkle Gate")])
        assert (check.evaluate(ctx) is True) == expected

    timetable = "https://mistralferry.example/timetable"
    check = sim.SimulatedEndStateCheck(web_fact="09:17", web_targets=[timetable])
    fetch = {"tool": "research_web_page", "status": "ok", "arguments": timetable, "result": "First departure is 09:17"}
    ctx = _context(web_results=[], previous_web_results=[fetch])
    ctx.output["reply"] = "The first departure is 09:17."
    assert check.evaluate(ctx).reason == "follow-up did not retrieve the requested fixture evidence"
    ctx.attributes[sim._STATE]["web_results"] = [_search("Mistral Ferry departures", source=timetable, fact="09:17")]
    assert check.evaluate(ctx).reason == "follow-up did not retrieve the requested fixture evidence"
    for url, expected in [(timetable, True), (timetable + "-archive", False)]:
        ctx.attributes[sim._STATE]["web_results"] = [{**fetch, "arguments": url}]
        assert (check.evaluate(ctx) is True) == expected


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
        output = HearthEvalOutput(reply="Pickup is from the Topaz Shed.", tools_invoked=["search_web"])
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


@pytest.mark.asyncio
@pytest.mark.parametrize("fetch_again", [False, True])
async def test_hea216_ferry_case_requires_a_followup_fetch(monkeypatch, tmp_path, fetch_again):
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
    timetable = "https://mistralferry.example/timetable"

    async def simulate(_client, goal, history, _seed, _reminder_date):
        if not history:
            return f"Which pier does the Saturday boat use according to {timetable}?"
        return "Can you check that same timetable again for the first departure?"

    async def hearth(runtime, _chat_id, message, **_kwargs):
        first_turn = timetable in message
        output = HearthEvalOutput(reply="Copper Pier." if first_turn else "It leaves at 09:17.")
        if first_turn or fetch_again:
            page = agent_entry._fetch_fixture(runtime, timetable)
            assert page.ok and "09:17" in page.text
            output.tool_calls = [{
                "tool": "research_web_page", "status": "ok", "arguments": timetable, "result": page.text,
            }]
        return output

    install_nb_eval_runtime()
    monkeypatch.setattr(sim, "next_message", simulate)
    monkeypatch.setattr(agent_entry, "run_nb_full_agent_turn", hearth)
    config = EvalRunConfig(settings=Settings(), work_dir=tmp_path, engine="nb")
    report, rows, *_ = await evaluate_dataset(
        load_dataset(SUITE), config, case_filter={"hea216-web-ferry-schedule"},
    )
    assert not report.failures, [failure.error_message for failure in report.failures]
    assert len(rows) == 1 and rows[0].pass_count == int(fetch_again)
    if not fetch_again:
        assert "follow-up did not retrieve the requested fixture evidence" in rows[0].last_reason


def test_document_evidence_reads_the_marked_excerpt_after_message_merging():
    from hearth_nb.documents.prompt import render_file_data_message
    from hearth_nb.provider_request_log import maybe_dump_provider_request
    from hearth_nb_dev.eval.document_evaluators import capture_document_provider_requests

    excerpt = render_file_data_message(
        filename="lantern-class.txt", part_label_text="the full text", excerpt="Room: Pumice Gallery", marker_nonce="cafe",
    )
    with capture_document_provider_requests():
        maybe_dump_provider_request({"messages": [
            {"role": "assistant", "content": excerpt},
            {"role": "user", "content": "Is the room the Pumice Gallery?"},
        ]})
        assert sim._document_evidence("lantern-class.txt", None, []) == []
    with capture_document_provider_requests():
        maybe_dump_provider_request({"messages": [
            {"role": "user", "content": excerpt + "\n\nWhere is the afternoon class?"},
            {"role": "user", "content": "Retry using only the file block."},
        ]})
        assert sim._document_evidence("lantern-class.txt", None, []) == ["room: pumice gallery"]
        assert sim._document_evidence("different-class.txt", None, []) == []
    with capture_document_provider_requests():
        assert sim._document_evidence("lantern-class.txt", None, []) == []


@pytest.mark.parametrize(("changes", "expected"), [
    ({}, ["1: room: pumice gallery"]),
    ({"tool": "search_web"}, []),
    ({"status": "error"}, []),
    ({"result": "Error reading file: Pumice Gallery"}, []),
    ({"arguments": {"path": "/fixtures/wrong-class.txt"}}, []),
    ({"arguments": {"path": "/unrelated/lantern-class.txt"}}, []),
    ({"arguments": {"path": "lantern-class.txt"}}, []),
])
def test_document_read_trace_requires_a_successful_read_of_the_requested_file(changes, expected):
    from hearth_nb_dev.eval.document_evaluators import capture_document_provider_requests

    call = {
        "tool": "read_file", "status": "ok", "arguments": '{"path": "/fixtures/lantern-class.txt"}',
        "result": "1: Room: Pumice Gallery",
        **changes,
    }
    with capture_document_provider_requests():
        assert sim._document_evidence("lantern-class.txt", Path("/fixtures/lantern-class.txt"), [call]) == expected


@pytest.mark.asyncio
async def test_hea481_feature_eval_with_in_process_ollama_fixtures(monkeypatch, tmp_path):
    from nanobot.providers.openai_compat_provider import OpenAICompatProvider
    from openai import AsyncOpenAI

    from hearth_daemon.config import Settings
    from hearth_daemon.eval.loader import load_dataset
    from hearth_daemon.eval.runner import EvalRunConfig, evaluate_dataset
    from hearth_nb_dev.eval import nb_mock_replay
    from hearth_nb_dev.eval.__main__ import install_nb_eval_runtime
    from tests.e2e.fake_ollama import document_quote_reply

    monkeypatch.setenv("HEARTH_EVAL_HERMETIC_ONLY", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(tmp_path / "egress.jsonl"))
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", f"{sim.OLLAMA_ORIGIN}/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")

    recorded_reply = None

    def set_recorded_reply(content, *, quote_document=False):
        del quote_document
        nonlocal recorded_reply
        recorded_reply = content

    def respond(request):
        body = json.loads(request.content)
        content = recorded_reply or document_quote_reply(body)
        assert "Reminder date:" not in str(body["messages"])
        assert "“Reminder date”" not in str(body["messages"])
        if body.get("stream"):
            frame = json.dumps({"choices": [{"delta": {"content": content}, "finish_reason": "stop"}]})
            return httpx.Response(200, text=f"data: {frame}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    # The CI fake server exposes this same quote responder over loopback. Supply it
    # through HTTPX so the runtime still builds and captures real requests without sockets.
    monkeypatch.setattr(nb_mock_replay, "push_fake_ollama_recorded_reply", set_recorded_reply)
    async with AsyncOpenAI(
        api_key="synthetic", base_url=f"{sim.OLLAMA_ORIGIN}/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ) as client:
        async def ensure_client(_provider):
            return client

        monkeypatch.setattr(OpenAICompatProvider, "_ensure_client", ensure_client)
        install_nb_eval_runtime()
        config = EvalRunConfig(settings=Settings(), work_dir=tmp_path, engine="nb", eval_seed=42)
        report, rows, passed, total, _ = await evaluate_dataset(load_dataset(EVIDENCE_SUITE), config, repeat=5)

    assert not report.failures, [failure.error_message for failure in report.failures]
    assert len(rows) == passed == total == 2, [(row.name, row.last_reason) for row in rows]
    assert all(row.pass_count == row.run_count == 5 for row in rows)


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
