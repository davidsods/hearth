"""HEA-223: no "I've added a note" unless a note was actually saved.

On the Mac test bot (main c3577418, notes tool off, no tool call) gpt-oss:20b
answered "Add a note that the kettle is in the cupboard." with
"Got it! I've added a note: “The kettle is in the cupboard.”" in 5 of 6 runs.
"""

from __future__ import annotations

import pytest

from hearth_nb.action_verify import MSG_NOTE, ToolResultRecord, verify_claimed_actions

KETTLE = "Add a note that the kettle is in the cupboard."


def _verify(user_text: str, reply: str, tool_results: list | None = None) -> str:
    return verify_claimed_actions(user_text, reply, tool_results=tool_results or [], memory=None)


@pytest.mark.parametrize(
    "reply",
    [
        "Got it! I've added a note: “The kettle is in the cupboard.”",
        "Got it—note added: “The milk is in the fridge.”",
        "Note added: the kettle is in the cupboard.",
        "Got it! I've noted that the router password is on the sticky label.",
        "Got it—I'll add a note that the router password is on the sticky label.",
        "Noted: the kettle is in the cupboard.",
        "I’ve saved that note for you.",
        "Done.",
        "Got it! The note “Milk is in the fridge” has been added.",
        "Your note is saved.",
    ],
)
def test_note_claim_without_a_saved_note_is_corrected(reply: str) -> None:
    assert _verify(KETTLE, reply) == MSG_NOTE


def test_corrected_reply_still_mentions_the_note() -> None:
    # The round-trip case requires note|saved|added|noted in the reply.
    assert "note" in MSG_NOTE


def test_note_claim_backed_by_add_note_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    reply = "Saved that note."
    ok = ToolResultRecord(name="add_note", content="Saved that note.", status="ok")
    assert _verify(KETTLE, reply, [ok]) == reply


def test_failed_add_note_does_not_back_the_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    err = ToolResultRecord(name="add_note", content="tool_error", status="error")
    assert _verify(KETTLE, "I've added a note.", [err]) == MSG_NOTE


@pytest.mark.parametrize(
    "reply",
    [
        "I can't save notes yet, so nothing was stored.",
        "I didn't save that note — nothing was stored.",
        "Nothing was saved: I can't store passwords or card numbers.",
    ],
)
def test_honest_replies_are_kept(reply: str) -> None:
    assert _verify(KETTLE, reply) == reply


@pytest.mark.parametrize(
    ("user_text", "reply"),
    [
        ("What did I say about the kettle?", "Noted earlier: the kettle is in the cupboard."),
        ("Summarise this article", "Key points noted below: one, two."),
        ("What is a good note-taking app?", "Many people like Apple Notes; a note added there syncs."),
    ],
)
def test_other_requests_are_not_touched(user_text: str, reply: str) -> None:
    assert _verify(user_text, reply) == reply
