"""Meeting notes to decisions, action items and follow-ups, end to end through chat (HEA-534). Synthetic notes only."""

import asyncio
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hearth_nb import app, apple_reminders, meeting_notes
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.mail import runtime
from hearth_nb.mail.draft_jxa import SAVE_NEW_DRAFT_JXA, assert_draft_jxa_never_transmits
from hearth_nb.mail.drafts import save_new_draft
from hearth_nb.mail.fixture import FixtureMailBackend, fixture_backend_has_no_send_surface, fixture_outbox_path
from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
from hearth_nb.tools import apple_notes
from hearth_nb.turn_policy import route_turn

_CHAT, _USER = "hea534-chat", "12345"
_NOW = datetime(2030, 5, 8, 10, tzinfo=ZoneInfo("America/New_York"))  # a Wednesday
_NOTES = """Garden planning
Date: May 6, 2030
- Agreed to plant tomatoes in bed 2, not bed 1
- Dana to order seeds by Friday
- Someone needs to fix the hose
- I'll book the hall by June 12
- Who has the shed key?"""


def _point(text, *lines):
    return {"text": text, "lines": list(lines)}


def _task(text, owner, due, *lines):
    return _point(text, *lines) | {"owner": owner, "due": due}


def _found(summary="", decisions=(), actions=(), questions=()):
    return {"summary": summary, "decisions": list(decisions), "action_items": list(actions), "open_questions": list(questions)}


_GARDEN = _found(
    "The group planned the garden.", [_point("Plant tomatoes in bed 2, not bed 1", 3)],
    [_task("Order seeds", "Dana", "Friday", 4), _task("Fix the hose", "", "", 5), _task("Book the hall", "me", "June 12", 6)],
    [_point("Who has the shed key?", 7)])


@pytest.fixture
def local(monkeypatch, tmp_path):
    folder = tmp_path / "allowed"
    folder.mkdir()
    flags = ("MEETING_NOTES", "APPLE_REMINDERS", "APPLE_NOTES", "APPLE_NOTES_WRITE", "MAIL_READ", "MAIL_DRAFT")
    for name, value in {
        "HOME": str(tmp_path), "HEARTH_DATA_DIR": str(tmp_path / "data"), "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:9",
        "HEARTH_NB_CONNECTION_SCOPES": "0",
        "HEARTH_EGRESS_EVAL_MODE": "1", "HEARTH_FILE_SEARCH_ROOTS": str(folder), "HEARTH_NB_FILE_READ": "1", "HEARTH_USER_TIMEZONE": "America/New_York",
        "HEARTH_NB_PERSISTED_APPROVALS_ENABLED": "0", "HEARTH_NB_CONFIRM_BUTTONS_ENABLED": "0",
    }.items() | {f"HEARTH_NB_{flag}_ENABLED": "1" for flag in flags}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setattr("hearth_nb.file_read_turn._spotlight", lambda *_: [])
    answers, asked = [], []

    async def respond(_settings, *, model_cls, user, **_kwargs):
        if model_cls is not meeting_notes._Found:
            return None
        asked.append(user)
        answer = answers.pop(0)
        return model_cls.model_validate(answer) if answer else None

    async def route(text, *_args, **_kwargs):
        return route_turn(text)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return _NOW.astimezone(tz)

    monkeypatch.setattr("hearth_nb.research_ollama.ollama_json_chat", respond)
    monkeypatch.setattr(app, "resolve_turn_route", route)
    monkeypatch.setattr(meeting_notes, "datetime", Clock)
    reminders = apple_reminders.FakeAppleRemindersBackend()
    mail = FixtureMailBackend(mailbox_path=tmp_path / "none.json", data_dir=tmp_path)
    monkeypatch.setattr(apple_reminders, "_TEST_BACKEND", reminders)
    monkeypatch.setattr(runtime, "_TEST_BACKEND", mail)
    apple_reminders.set_apple_reminders_clock_for_tests(_NOW)
    apple_notes.set_apple_notes_fixture_for_tests(())
    meeting_notes._SESSIONS.clear()
    settings = app.load_settings()
    yield SimpleNamespace(settings=settings, gate=approval_gate_for(settings), folder=folder, tmp=tmp_path, answers=answers, asked=asked, reminders=reminders)
    meeting_notes._SESSIONS.clear()
    apple_reminders.set_apple_reminders_clock_for_tests(None)
    apple_notes.set_apple_notes_fixture_for_tests(None)


def _say(local, text, user=_USER):
    return asyncio.run(app.chat(text, settings=local.settings, chat_id=_CHAT, user_id=user, approval_gate=local.gate, source_message_id="11"))


def _confirm(local, reply, answer="yes"):
    pending = local.gate.get_pending(_CHAT)
    mark_confirm_delivered_after_send(local.gate, _CHAT, pending.action_id, user_id=_USER, sent_text=reply)
    return _say(local, f"{answer}:{pending.action_id}")


def _drafts(local):
    path = fixture_outbox_path(local.tmp)
    return list(json.loads(path.read_text())["drafts"].values()) if path.exists() else []


def _written(local):
    return len(local.reminders.writes), len(apple_notes._TEST_NOTES_ROWS or ()), len(_drafts(local))


def _garden(local):
    local.answers.append(_GARDEN)
    return _say(local, f"Clean up these meeting notes:\n{_NOTES}")


def _check(text, *found):
    return meeting_notes._check(meeting_notes._source_lines(text)[0], [meeting_notes._Found.model_validate(one) for one in found])


def test_structures_pasted_notes(local):
    reply = _garden(local)
    assert "Decisions\n- Plant tomatoes in bed 2, not bed 1" in reply
    assert "1. Order seeds (Dana, due Friday)\n2. Fix the hose (no owner given, no date given)\n3. Book the hall (you, due June 12)" in reply
    assert "Open questions\n- Who has the shed key?" in reply and "Nothing is saved yet" in reply
    assert _written(local) == (0, 0, 0) and not local.gate.has_pending(_CHAT)
    assert "Clean up these" not in local.asked[0] and "4. - Dana to order seeds by Friday" in local.asked[0]


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_reminders_wait_for_yes(local, answer):
    _garden(local)
    reply = _say(local, "Add reminders for 1, 2 and 3")
    assert "- Order seeds (Dana): Fri May 10, 2030 at 9:00 AM EDT" in reply and "- Fix the hose: no date" in reply
    assert "- Book the hall: Wed Jun 12, 2030 at 9:00 AM EDT" in reply and "“Friday” from the date in the notes, May 6, 2030" in reply
    assert _written(local) == (0, 0, 0)
    done = _confirm(local, reply, answer)
    if answer == "no":
        assert _written(local) == (0, 0, 0)
        return
    assert "Added 3 reminders" in done
    assert [(row["title"], row["due_at"] and row["due_at"].isoformat()) for row in local.reminders.writes] == [
        ("Order seeds (Dana)", "2030-05-10T13:00:00+00:00"), ("Fix the hose", None), ("Book the hall", "2030-06-12T13:00:00+00:00")]


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_note_waits_for_yes(local, answer):
    _garden(local)
    reply = _say(local, "save it to Notes")
    assert "Garden planning" in reply and "Order seeds (Dana, due Friday)" in reply and _written(local) == (0, 0, 0)
    _confirm(local, reply, answer)
    assert _written(local) == (0, int(answer == "yes"), 0)
    if answer == "yes":
        assert "Book the hall (me, due June 12)" in apple_notes._TEST_NOTES_ROWS[0]["body"]


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_mail_is_only_ever_a_draft(local, answer):
    _garden(local)
    reply = _say(local, "Email the action items to dana@example.com")
    assert "It won't be sent" in reply and "To: dana@example.com" in reply and "Subject: Follow-up: Garden planning" in reply
    assert "tomatoes" not in reply and _written(local) == (0, 0, 0)
    done = _confirm(local, reply, answer)
    assert _written(local) == (0, 0, int(answer == "yes"))
    if answer == "yes":
        draft = _drafts(local)[0]
        assert "has not been sent" in done and draft["to"] == ["dana@example.com"] and "Order seeds (Dana, due Friday)" in draft["body"]


def test_draft_without_an_address_has_none(local):
    _garden(local)
    assert "To: (empty" in _say(local, "draft a follow-up email to Dana")


def test_what_cannot_be_shown_exactly_is_not_proposed(local, monkeypatch):
    _garden(local)
    monkeypatch.setattr("hearth_nb.reply_sanitize.sanitize_assistant_reply", lambda text: text.replace("Dana", ""))
    assert "can't be shown to you exactly" in _say(local, "Add reminders for 1") and not local.gate.has_pending(_CHAT)


def test_which_reminders(local):
    _garden(local)
    assert "numbered 1 to 3" in _say(local, "Add reminders for 2 and 7")
    mine = _say(local, "remind me about my action items")
    assert "Book the hall" in mine and "Order seeds" not in mine
    _confirm(local, mine, "no")
    both = _say(local, "Could you add reminders for number 1 and number 3?")
    assert "Order seeds" in both and "Book the hall" in both and "hose" not in both
    _confirm(local, both, "no")
    danas = _say(local, "add reminders for Dana's items")
    assert "Order seeds" in danas and "hose" not in danas
    _confirm(local, danas, "no")
    later = _say(local, "remind me about number 2 tomorrow at 3 pm")
    assert "- Fix the hose: Thu May 9, 2030 at 3:00 PM EDT" in later
    assert _written(local) == (0, 0, 0)


def test_unowned_items_are_not_taken_as_mine(local):
    local.answers.append(_found(actions=[_task("Order seeds", "Dana", "", 1), _task("Paint the fence", "Lee", "", 2)]))
    _say(local, "Clean up these meeting notes:\nDana to order seeds for the garden\nLee to paint the fence")
    assert "don't say which action items are yours" in _say(local, "remind me about my action items")


def test_reminder_failures_are_named(local, monkeypatch):
    _garden(local)
    reply = _say(local, "Add reminders for all of them")
    write = local.reminders.write_reminder
    monkeypatch.setattr(local.reminders, "write_reminder", lambda **row: "I couldn't save that." if "hose" in row["title"] else write(**row))
    done = _confirm(local, reply)
    assert "Added 2 reminders" in done and "Not added:\n- Fix the hose" in done


@pytest.mark.parametrize("flag, ask, reply", [
    ("APPLE_REMINDERS", "add reminders for 1 and 2", "Reminders is turned off"), ("APPLE_NOTES_WRITE", "save it to Notes", "Apple Notes is turned off"),
    ("MAIL_DRAFT", "draft a follow-up email", "drafts are turned off")])
def test_only_offers_what_is_on(local, monkeypatch, flag, ask, reply):
    monkeypatch.setenv(f"HEARTH_NB_{flag}_ENABLED", "0")
    offered = _garden(local).splitlines()[-1]
    assert {"APPLE_REMINDERS": "add reminders", "APPLE_NOTES_WRITE": "Apple Notes", "MAIL_DRAFT": "email"}[flag] not in offered
    assert reply in _say(local, ask) and not local.gate.has_pending(_CHAT)


def test_reads_a_local_transcript(local):
    (local.folder / "team standup.txt").write_text(_NOTES)
    local.answers.append(_GARDEN)
    reply = _say(local, "What are the action items in team standup.txt?")
    assert "1. Order seeds (Dana, due Friday)" in reply and "tomatoes" not in reply
    assert "tomatoes" in _say(local, "save it to Notes")


def test_file_limits(local, monkeypatch):
    private = local.tmp / "private.txt"
    private.write_text("OUTSIDE")
    assert "OUTSIDE" not in _say(local, f"Summarize the meeting notes in {private}")
    assert "couldn't find a file called gone.txt" in _say(local, "Summarize the meeting notes in gone.txt")
    (local.folder / "link.txt").symlink_to(private)
    assert "OUTSIDE" not in _say(local, "Clean up the meeting notes in link.txt")
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "0")
    assert "turned off" in _say(local, "Clean up the meeting notes in a.txt")
    assert not local.asked


def test_long_notes_are_read_in_parts(local, monkeypatch):
    monkeypatch.setattr(meeting_notes, "_CHUNK_CHARS", 90)
    local.answers += [_found(actions=[_task("Order seeds for the garden", "Dana", "", 1)]), _found(actions=[_task("Paint the old fence", "Lee", "", 4)])]
    reply = _say(local, "Clean up these meeting notes:\nDana to order seeds for the garden\nThe weather was nice today\nEverybody had coffee\nLee to paint the old fence")
    assert len(local.asked) == 2 and "1. Order seeds for the garden (Dana" in reply and "2. Paint the old fence (Lee" in reply
    monkeypatch.setattr(meeting_notes, "_MAX_CHARS", 60)
    local.answers.append(_found(actions=[_task("Order seeds for the garden", "Dana", "", 1)]))
    assert "only went through the first 60 characters" in _say(local, "Clean up these meeting notes:\nDana to order seeds for the garden\nThe weather was nice\nLee to paint the old fence")


def test_model_failure_saves_nothing(local):
    local.answers += [None, None]
    assert "Nothing was saved" in _say(local, f"Clean up these meeting notes:\n{_NOTES}")
    assert not meeting_notes._SESSIONS


def test_result_is_for_one_person_and_fades(local, monkeypatch):
    _garden(local)
    assert [key[1] for key in meeting_notes._SESSIONS] == [_USER]
    ctx = SimpleNamespace(user_text="save it to Notes", user_id="someone-else", chat_id=_CHAT, file_context=None, doc_view=None, handler_notes={}, state=SimpleNamespace(tool_results=[]))
    assert not meeting_notes.should_run(ctx)
    ctx.user_id = _USER
    assert meeting_notes.should_run(ctx)
    ctx.user_text = "thanks"
    for _ in range(4):
        meeting_notes.remember_turn(ctx)
    ctx.user_text = "save it to Notes"
    assert not meeting_notes.should_run(ctx)


def test_off_by_default(local, monkeypatch):
    monkeypatch.delenv(meeting_notes.FLAG)
    ctx = SimpleNamespace(user_text=f"Clean up these meeting notes:\n{_NOTES}", user_id=_USER, chat_id=_CHAT, file_context=None, doc_view=None, handler_notes={})
    assert not meeting_notes.should_run(ctx)
    monkeypatch.setenv(meeting_notes.FLAG, "1")
    assert meeting_notes.should_run(ctx)


# --- What the code lets through -----------------------------------------------------------------------------------------------------------------


def test_made_up_owners_and_dates_are_dropped():
    found = _check(
        "Someone needs to fix the hose\nDana to order seeds\nLee can't paint the fence, so it is open",
        _found(actions=[_task("Fix the hose", "Dana", "tomorrow", 1), _task("Order seeds", "Dana", "by Friday", 2), _task("Paint the fence", "Lee", "", 3)]))
    assert [(action.owner, action.due) for action in found.actions] == [("", ""), ("Dana", ""), ("", "")]


def test_speaker_who_takes_it_on_is_the_owner():
    text = "Maya: Tom, can you tell the vendor?\nTom: Sure, I'll do that tomorrow.\nPriya: I'll update the website copy.\nMaya: Someone should book lunch."
    found = _check(text, _found(actions=[_task("Tell the vendor", "Tom", "tomorrow", 1), _task("Update the website copy", "me", "", 3), _task("Book lunch", "Maya", "", 4)]))
    assert [(action.owner, action.due) for action in found.actions] == [("Tom", "tomorrow"), ("Priya", ""), ("", "")]


def test_a_name_label_in_plain_notes_is_the_owner():
    found = _check("Roof quotes came in\nPaul: check the insurance\nDues stay the same\nI need to email the parents before Thursday",
                   _found(actions=[_task("Check the insurance", "Paul", "", 2), _task("Email the parents", "me", "Thursday", 4)]))
    assert found.actions == (meeting_notes.Action("Check the insurance", "Paul"), meeting_notes.Action("Email the parents", "You", "before Thursday"))


def test_plainly_stated_owner_and_date_are_kept_when_the_model_leaves_them_out():
    text = "I need to email the parents before Thursday\nWe book the hall for the June 12 open day\nLee can paint the fence by June 3 or by June 9"
    found = _check(text, _found(actions=[_task("Email the parents", "", "", 1), _task("Book the hall", "", "", 2), _task("Paint the fence", "Lee", "", 3)]))
    assert [(action.owner, action.due) for action in found.actions] == [("You", "before Thursday"), ("", ""), ("Lee", "")]
    spoken = _check("Kim: The printer broke.\nLee: Again?\nKim: I'll call the shop.", _found(actions=[_task("Call the shop", "", "", 3)]))
    assert spoken.actions[0].owner == "Kim"


def test_a_not_in_another_clause_does_not_change_the_wording():
    assert _check("Tom: I'd rather move it to the 21st, QA isn't done.\nLunch", _found(decisions=[_point("Move it to the 21st", 1)])).decisions == ("Move it to the 21st",)


def test_a_no_in_the_next_line_does_not_change_the_wording():
    text = "Maya: Tom, can you tell the vendor?\nTom: Sure, I'll do that tomorrow.\nMaya: And the budget?\nTom: No idea yet."
    assert _check(text, _found(actions=[_task("Tell the vendor", "Tom", "tomorrow", 1, 2)])).actions == (meeting_notes.Action("Tell the vendor", "Tom", "tomorrow"),)


@pytest.mark.parametrize("text, line, shown", [
    ("Move the launch to the 28th", "Let's move the launch to the 21st", "Let's move the launch to the 21st"),
    ("Hire a photographer", "Agreed not to hire a photographer", "Agreed not to hire a photographer"),
    ("Kim will hire a photographer for launch", "Agreed to hire a photographer for launch", "Agreed to hire a photographer for launch"),
])
def test_changed_meaning_falls_back_to_the_notes(text, line, shown):
    assert _check(f"{line}\nThe weather was nice\nLunch was late", _found(decisions=[_point(text, 1)])).decisions == (shown,)


def test_a_turned_down_idea_is_not_shown_as_a_question():
    text = "Priya: Should we also hire a photographer?\nMaya: No, let's skip that.\nTom: Fine."
    assert _check(text, _found(decisions=[_point("Do not hire a photographer", 1, 2)])).decisions == ("Do not hire a photographer",)
    assert _check(text, _found(decisions=[_point("Don't hire a photographer", 2)])).decisions == ("Don't hire a photographer",)
    assert _check(text, _found(decisions=[_point("Never hire a photographer in 2031", 1, 2)])).decisions == ()


def test_a_reply_on_its_own_belongs_to_the_line_it_answers():
    text = "Maya: Move the launch to the 21st.\nMaya: Tom, can you tell the vendor?\nTom: Sure, I'll do that tomorrow.\nPriya: I'll check about Monday."
    found = _check(text, _found(actions=[_task("Tell the vendor about the moved launch", "Tom", "", 3), _task("Check about Monday", "Priya", "", 4)]))
    assert found.actions == (meeting_notes.Action("Tell the vendor about the moved launch", "Tom", "tomorrow"), meeting_notes.Action("Check about Monday", "Priya"))


def test_work_that_follows_from_an_unanswered_question():
    text = "Maya: What will the extra week cost us?\nTom: No idea yet. We need numbers from finance first.\nMaya: Okay."
    found = _check(text, _found(actions=[_task("Get numbers from finance on the extra week", "", "", 1, 2), _task("Study the extra week cost in depth with Zed", "", "", 1)]))
    assert [action.task for action in found.actions] == ["Get numbers from finance on the extra week"]


def test_a_number_from_the_lines_before():
    text = "Maya: Let's move the launch to the 21st.\nPriya: Works for me.\nMaya: Tom, can you tell the vendor?\nTom: Sure, I'll do that."
    assert _check(text, _found(actions=[_task("Tell the vendor about the 21st", "Tom", "", 3, 4)])).actions[0].task == "Tell the vendor about the 21st"
    assert _check(text, _found(actions=[_task("Tell the vendor about the 28th", "Tom", "", 3, 4)])).actions[0].task == "Tell the vendor"


def test_points_that_are_not_in_the_notes_are_dropped():
    found = _check("Dana to order seeds\nThe weather was nice", _found("They met on Monday. They spoke about seeds.", [_point("Expand abroad next quarter", 2)], [_task("Wire the deposit", "", "", 9)]))
    assert (found.summary, found.decisions, found.actions) == ("They spoke about seeds.", (), ())


def test_repeated_points_are_merged():
    found = _check("Dana to order seeds by Friday\nLunch\nDana to order seeds", _found(actions=[_task("Order seeds", "", "", 1)]), _found(actions=[_task("Order seeds", "Dana", "Friday", 1)]))
    assert found.actions == (meeting_notes.Action("Order seeds", "Dana", "Friday"),)


@pytest.mark.parametrize("words, held, due", [
    ("Friday", None, "2030-05-10T09:00"), ("Friday", date(2030, 5, 3), None), ("Friday", date(2030, 5, 6), "2030-05-10T09:00"), ("Friday, June 14", None, "2030-06-14T09:00"), ("June 12", None, "2030-06-12T09:00"), ("today", None, "2030-05-08T17:00"),
    ("before Friday", None, "2030-05-09T09:00"), ("before June 12", None, "2030-06-11T09:00"), ("next week", None, None), ("next Friday", None, None), ("5/6", None, None), ("May 1, 2030", None, None), ("ASAP", None, None), ("", None, None)])
def test_due_dates(monkeypatch, words, held, due):
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", "America/New_York")
    got, note = meeting_notes._due_at(words, held, _NOW)
    assert (got and got.isoformat()[:16]) == due and bool(note or due or not words)


@pytest.mark.parametrize("top, day", [
    ("Garden planning, May 6, 2030", date(2030, 5, 6)), ("Planning\nMonday, May 6, 2030", date(2030, 5, 6)), ("Planning\nDate: 2030-05-06", date(2030, 5, 6)),
    ("Planning\n- Dana to order seeds by June 7, 2030", None), ("Order seeds by June 7, 2030", None), ("Planning\nTrip is June 7, 2030", None)])
def test_date_of_the_meeting(monkeypatch, top, day):
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", "America/New_York")
    assert meeting_notes._held(top.splitlines()) == day


@pytest.mark.parametrize("text, wanted", [
    ("Can you turn this transcript into action items?", True), ("Here are my notes from the meeting", True), ("Notes from standup, please clean up", True),
    ("What was decided?", True), ("Summarize this article:", False), ("Remind me to send the meeting notes", False), ("How do I write good meeting minutes?", False),
    ("Translate these meeting notes into Spanish", False), ("Give me a template for meeting minutes", False)])
def test_requests(text, wanted):
    assert meeting_notes._is_request(text) is wanted


@pytest.mark.parametrize("text, wanted", [
    ("save it to Notes", "notes"), ("Save this", "notes"), ("Save the decisions to a note", "notes"), ("add milk to my notes", ""), ("make a note to call the bank", ""),
    ("add reminders for 1 and 3", "reminders"), ("add all of them to reminders", "reminders"), ("remind me to buy milk", ""), ("set a reminder for 3 pm", ""),
    ("did you add the reminders for all items?", ""), ("draft a follow-up email to sam@example.com", "mail"), ("write a recap email for the team", "mail"),
    ("draft an email to my landlord about the rent", ""), ("write a poem about notes", ""), ("add them to my grocery list", ""), ("what notes did you save?", "")])
def test_follow_ups(text, wanted):
    assert meeting_notes._follow_up(text) == wanted


def test_draft_script_only_saves(monkeypatch, tmp_path):
    assert_draft_jxa_never_transmits()
    assert "draft.save()" in SAVE_NEW_DRAFT_JXA and not re.search(r"\bsend\b", SAVE_NEW_DRAFT_JXA, re.I)
    assert fixture_backend_has_no_send_surface(FixtureMailBackend(mailbox_path=tmp_path / "none.json", data_dir=tmp_path))
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.OsascriptMailBackend())
    for answer, said in (({"draft_id": "7"}, "has not been sent"), ({"error": "recipient_mismatch"}, "no draft was saved"), ({"error": "timeout"}, "Check Drafts"), ({}, "no draft was saved")):
        monkeypatch.setattr("hearth_nb.mail.drafts._run_jxa", lambda script, payload, answer=answer: answer)
        assert said in save_new_draft(["a@example.com"], "Hi", "Text")


@pytest.mark.skipif(sys.platform != "darwin" or not os.path.exists("/usr/bin/osacompile"), reason="needs macOS")
def test_draft_script_compiles(tmp_path):
    source = tmp_path / "draft.js"
    source.write_text(SAVE_NEW_DRAFT_JXA)
    subprocess.run(["/usr/bin/osacompile", "-l", "JavaScript", "-o", str(tmp_path / "draft.scpt"), str(source)], check=True)
