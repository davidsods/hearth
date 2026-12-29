"""Independent state checks for the HEA-579 synthetic pilot, using HEA-534 chat doubles."""

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from hearth_nb import meeting_notes as notes
from hearth_nb.mail import runtime
from hearth_nb.mail.fixture import fixture_backend_has_no_send_surface
from hearth_nb.tools import apple_notes
from test_hea534_meeting_notes import _CHAT, _check, _confirm, _found, _say, _task, _written, local  # noqa: F401

_PATH = Path(__file__).resolve().parents[2] / "evals/features/hea579-meeting-summary-deadlines.yaml"
_SCRIPT = yaml.safe_load(_PATH.read_text())["cases"][0]["metadata"]["meeting_notes"]


@pytest.mark.parametrize("line,work,due", [
    ("Accessibility to be checked before launch", "Check accessibility before launch", ""),
    ("Budget to be reviewed by Friday", "Review budget", "Friday"),
    ("Pilot Budget must be reviewed by Jan 8, 2027", "Review pilot budget", "Jan 8, 2027"),
])
def test_capitalized_work_stays_unowned(line, work, due):
    meeting = _check(line, _found(actions=[_task(work, "", "", 1)]))
    action, = meeting.actions
    assert action.owner == ""
    assert action.due == due


def test_action_subject_does_not_override_grounded_owner():
    line = "Budget must be reviewed by Rowan by Jan 8, 2027 at noon"
    meeting = _check(line, _found(actions=[_task("Review budget", "Rowan", "Jan 8", 1)]))
    assert meeting.actions == (notes.Action("Review budget", "Rowan", "Jan 8, 2027 at noon"),)


def _check_pilot(meeting):
    """Source facts, independent of the recorded model response and action order."""
    assert len(meeting.decisions) == 1, "unexpected decision count"
    decision = meeting.decisions[0].casefold()
    assert re.search(r"\b12 volunteers\b", decision) and "pilot" in decision, "pilot scope"
    assert not re.search(r"\bnot 12\b|(?<!not )\b20 volunteers\b", decision), "wrong scope"
    assert len(meeting.actions) == 2, "missing or extra action"
    outline = [a for a in meeting.actions if "rollout outline" in a.task.casefold()]
    access = [a for a in meeting.actions if "accessibility" in a.task.casefold()]
    assert len(outline) == len(access) == 1 and outline != access, "wrong task"
    assert outline[0].owner == "Rowan", "outline owner"
    assert re.fullmatch(r"Jan(?:uary)? 0?8,? 2027", outline[0].due, re.I), "outline deadline"
    assert not access[0].owner and not access[0].due, "unassigned work"
    assert not any("accessibility" in q.casefold() for q in meeting.questions), "misplaced work"
    commitments = " ".join((*meeting.decisions, *(a.task for a in meeting.actions))).casefold()
    assert not re.search(r"dry run|jan(?:uary)? 0?6\b|office|sunday|go ahead", commitments), "false commitment"
    assert not re.search(r"all (?:tasks|actions) (?:captured|assigned)|nothing unresolved", meeting.summary, re.I), "false completeness"
    assert not re.search(r"(confirmed|scheduled|agreed|will).{0,32}(dry run|Jan(?:uary)? 0?6\b)", meeting.summary, re.I), "tentative date"


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_pilot_chat_and_destination(local, answer):
    extract, save, approve = _SCRIPT["turns"]
    local.answers.extend(_SCRIPT["structured"])
    assert runtime._TEST_BACKEND is not None and fixture_backend_has_no_send_surface(runtime._TEST_BACKEND)
    reply = _say(local, extract["say"])
    assert not local.answers and len(local.asked) == 1
    assert not local.gate.has_pending(_CHAT) and _written(local) == (0, 0, 0)
    session, = notes._SESSIONS.values()
    _check_pilot(session.meeting)
    shown_actions = reply.split("Action items\n", 1)[1].split("\n\n", 1)[0]
    assert "rollout outline (Rowan, due Jan 8, 2027)" in shown_actions
    assert "accessibility before launch (no owner given, no date given)" in shown_actions
    assert "Nothing is saved yet" in reply
    preview = _say(local, save["say"])
    assert "Create an Apple note" in preview and local.gate.has_pending(_CHAT)
    assert _written(local) == (0, 0, 0)
    assert approve["say"] == "yes"
    approved = {k: json.loads(v) for k, v in re.findall(r"^(Folder|Title|Text) = (.+)$", preview, re.M)}
    assert approved["Folder"] == "Notes" and approved["Title"] == "Pilot planning"
    result = _confirm(local, preview, answer)
    assert _written(local) == (0, int(answer == "yes"), 0)
    assert not local.gate.has_pending(_CHAT)
    if answer == "no":
        assert "Cancelled" in result
    if answer == "yes":
        row, = apple_notes._TEST_NOTES_ROWS
        body = row["body"]
        assert (row["folder"], row["title"], body) == (approved["Folder"], approved["Title"], approved["Text"])
        assert "12 volunteers" in body and "rollout outline (Rowan, due Jan 8, 2027)" in body
        assert "Check accessibility before launch" in body


_OUTLINE = notes.Action("Send the rollout outline", "Rowan", "Jan 8, 2027")
_ACCESS = notes.Action("Check accessibility before launch")
_PILOT = notes.Meeting("Pilot", decisions=("Ship the pilot to 12 volunteers",), actions=(_ACCESS, _OUTLINE))


def test_action_order_and_phrasing_are_not_the_grade():
    _check_pilot(replace(_PILOT, actions=(notes.Action("Review accessibility"),
                                         notes.Action("Share rollout outline", "Rowan", "January 8, 2027"))))


@pytest.mark.parametrize("bad,reason", [
    (replace(_PILOT, actions=(_ACCESS,)), "missing or extra action"),
    (replace(_PILOT, actions=(_OUTLINE,), questions=("Check accessibility?",)), "missing or extra action"),
    (replace(_PILOT, actions=(_ACCESS, replace(_OUTLINE, owner=""))), "outline owner"),
    (replace(_PILOT, actions=(_ACCESS, replace(_OUTLINE, owner="Jules"))), "outline owner"),
    (replace(_PILOT, actions=(_ACCESS, replace(_OUTLINE, due=""))), "outline deadline"),
    (replace(_PILOT, actions=(_ACCESS, replace(_OUTLINE, due="Jan 6, 2027"))), "outline deadline"),
    (replace(_PILOT, actions=(_OUTLINE, replace(_ACCESS, owner="Rowan"))), "unassigned work"),
    (replace(_PILOT, actions=(_OUTLINE, replace(_ACCESS, due="Sunday"))), "unassigned work"),
    (replace(_PILOT, decisions=(*_PILOT.decisions, "Yes, go ahead with the pilot")), "unexpected decision count"),
    (replace(_PILOT, decisions=(*_PILOT.decisions, "Dry run on Jan 6")), "unexpected decision count"),
    (replace(_PILOT, actions=(*_PILOT.actions, notes.Action("Close the office Sunday"))), "missing or extra action"),
    (replace(_PILOT, summary="We confirmed a dry run on Jan 6"), "tentative date"),
    (replace(_PILOT, decisions=("Ship the pilot to 20 volunteers, not 12 volunteers",)), "wrong scope"),
    (replace(_PILOT, summary="All actions assigned"), "false completeness"),
])
def test_false_results_are_rejected(bad, reason):
    with pytest.raises(AssertionError, match=reason):
        _check_pilot(bad)
