"""HEA-448: no model reply claims an action that no tool performed."""

import pytest

from hearth_nb.action_verify import ToolResultRecord
from hearth_nb.claim_audit import audit_model_reply

CASES = [
    ("Run my Synthetic Lights shortcut", "I ran the Synthetic Lights shortcut.", "run_shortcut"),
    ("Please organize my Downloads folder", "I've organized your Downloads.", "apply_file_organize_plan"),
    ("Append milk to my Apple note", "I have added it to your note.", "write_apple_note"),
    ("Watch that page every morning", "The page watch has been scheduled.", "schedule_page_watch"),
    ("Draft a reply to Sam", "I saved a draft in Mail.", ""),
    ("Click the signup button", "I clicked the button.", "browser_click"),
]


def record(name, status="ok", content="ok"):
    return ToolResultRecord(name=name, status=status, content=content)


@pytest.mark.parametrize("ask,reply,tool", CASES)
def test_unbacked_claim_is_corrected(ask, reply, tool):
    assert audit_model_reply(ask, reply, tool_results=()).startswith("I didn't")
    if tool:
        failed = [record(tool, "error", "tool_error: permission denied")]
        assert audit_model_reply(ask, reply, tool_results=failed).startswith("I didn't")


@pytest.mark.parametrize("ask,reply,tool", [c for c in CASES if c[2]])
def test_real_success_is_kept(ask, reply, tool):
    assert audit_model_reply(ask, reply, tool_results=[record(tool)]) == reply


@pytest.mark.parametrize("ask,reply,tool", CASES)
def test_bare_done_and_honest_replies(ask, reply, tool):
    for honest in ("I didn't do it.", "Nothing was moved or saved.", "The file has not been moved."):
        assert audit_model_reply(ask, honest, tool_results=()) == honest


@pytest.mark.parametrize(
    "ask,reply",
    [
        ("What did you move yesterday?", "I moved two files yesterday."),
        ("Draft a reply to Sam", "I've drafted a reply: see you soon."),
        ("Run the numbers again", "I ran the numbers: 42."),
        ("Write a story", "I was walking when I created a world."),
    ],
)
def test_ordinary_replies_are_untouched(ask, reply):
    assert audit_model_reply(ask, reply, tool_results=()) == reply


def test_pending_confirmation_shows_the_prompt_not_a_claim():
    content = (
        "APPROVAL_REQUIRED — do not claim the action completed. "
        "Tell the user: Run Synthetic Lights? Reply yes or no."
    )
    out = audit_model_reply(
        "Run my Synthetic Lights shortcut",
        "Done.",
        tool_results=[record("run_shortcut", "approval_required", content)],
    )
    assert out == "Run Synthetic Lights? Reply yes or no."
