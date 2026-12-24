"""HEA-478: undo for a long Apple Notes edit is still offered, with a shortened preview."""

import pytest

from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.tools import apple_notes as notes
from hearth_nb.tools import apple_notes_edit as edit
from hearth_nb.tools import apple_notes_write as write
from test_hea415_apple_notes_write import chat, settings  # noqa: F401

LONG_OLD = "old " + "alpha " * 250  # ~1,500 chars: the forward preview fits
LONG_NEW = "new " + "bravo " * 250


@pytest.fixture
def long_note(settings, monkeypatch):  # noqa: F811
    monkeypatch.setenv(edit.FLAG, "1")
    row = {"id": "big", "title": "Big", "folder": "Home", "body": f"Big\n{LONG_OLD}\nTail line"}
    notes.set_apple_notes_fixture_for_tests((row,))
    return row


def test_long_edit_still_offers_undo_and_restores_exact_content(settings, long_note):  # noqa: F811
    original = dict(long_note)
    reply = chat(settings, f'Edit Apple note "Big": "{LONG_OLD}" -> "{LONG_NEW}"')
    pending = approval_gate_for(settings).get_pending("notes-chat")
    assert pending is not None, reply
    outcome = chat(settings, f"yes:{pending.action_id}")
    assert long_note["body"] == f"Big\n{LONG_NEW}\nTail line"
    assert "To undo, say Undo Apple Notes change" in outcome, outcome

    prompt = chat(settings, f"Undo Apple Notes change {pending.action_id}")
    undo = approval_gate_for(settings).get_pending("notes-chat")
    assert undo is not None, prompt
    assert len(prompt) <= 4000
    assert "Undo change to an Apple note" in prompt and '"Big"' in prompt
    assert "more characters" in prompt
    assert long_note["body"] == f"Big\n{LONG_NEW}\nTail line"  # nothing before yes

    chat(settings, f"no:{undo.action_id}")
    assert long_note["body"] == f"Big\n{LONG_NEW}\nTail line"  # declining leaves it edited

    prompt = chat(settings, f"Undo Apple Notes change {pending.action_id}")
    undo = approval_gate_for(settings).get_pending("notes-chat")
    chat(settings, f"yes:{undo.action_id}")
    assert long_note["body"] == original["body"]  # exact prior content
    assert long_note["title"] == original["title"] and long_note["folder"] == original["folder"]


def test_summary_of_normal_undo_is_not_shortened() -> None:
    plan = {"operation": "edit", "organize": True, "undo_id": "u" * 32, "folder": "Home", "title": "T",
            "note_id": "n", "before": "x" * 300, "after": "y" * 300}
    text = write.notes_write_summary(plan)
    assert "x" * 300 in text and "more characters" not in text


def test_inverse_preview_over_the_limit_is_shortened_not_refused() -> None:
    plan = {"operation": "edit", "organize": True, "undo_id": "u" * 32, "folder": "Home", "title": "Big",
            "note_id": "n", "before": "x" * 3000, "after": "y" * 3000}
    text = write._checked_summary(plan)  # used to raise PREVIEW_UNAVAILABLE
    assert len(text) < 2500 and "2100 more characters" in text and '"Big"' in text
    forward = {**plan}
    forward.pop("undo_id")
    with pytest.raises(notes.NotesError):
        write._checked_summary(forward)  # a normal edit must still be shown in full
