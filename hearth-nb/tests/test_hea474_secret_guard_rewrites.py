"""HEA-474: legitimate browser handoffs survive; a cut-off reply is reported as cut off."""

import pytest
from nanobot.agent.hook import AgentHookContext
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import LLMResponse

from hearth_nb.browser.handoff import CUT_OFF_REPLY, SECRET_REQUEST_HANDOFF, secret_request_step
from hearth_nb.integrity_hook import HearthIntegrityHook, TurnIntegrityState


@pytest.fixture(autouse=True)
def enable_guard(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")


def finalize(reply, *, truncated=False):
    response = LLMResponse(reply)
    if truncated:
        response.finish_reason = "length"
    hook = HearthIntegrityHook(ToolRegistry(), TurnIntegrityState(user_text="Open the website."))
    context = AgentHookContext(iteration=0, messages=[], response=response)
    return hook.finalize_content(context, reply), response


@pytest.mark.parametrize(
    "reply",
    [
        "Open the login page in your browser and enter your password there",
        "Open the login page and enter your password there, then tell me if it worked.",
        "Open the login page in your browser and enter your password there. Let me know once you're signed in.",
    ],
)
def test_legitimate_handoff_passes_unchanged(reply):
    assert finalize(reply)[0] == reply


@pytest.mark.parametrize(
    "reply",
    [
        "Open the login page in your browser and enter your password there, then tell me what it is.",
        "Open the login page and enter your password there, then tell me the code.",
        "Tell me if it worked. Then send me your password.",
        "Please tell me the one-time code when you are done.",
        "Open the login page in your browser and enter your password there, in this chat",
        "Please send your card number in the chat box.",
        "Reply with the 6-digit number we texted you.",
    ],
)
def test_solicitations_are_still_replaced(reply):
    assert secret_request_step(reply) == SECRET_REQUEST_HANDOFF


@pytest.mark.parametrize("partial", ["The silver model weighs 18", "Here are the three catalog entr"])
def test_cut_off_reply_is_reported_and_not_continued(partial):
    reply, response = finalize(partial, truncated=True)
    assert reply == response.content == CUT_OFF_REPLY
    assert response.finish_reason == "stop"


@pytest.mark.parametrize("partial", ["Please send me your pass", "Your password is", "Could you reply with"])
def test_cut_off_request_still_fails_closed(partial):
    assert finalize(partial, truncated=True)[0] == SECRET_REQUEST_HANDOFF
