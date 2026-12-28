"""HEA-653: the browser's secret guard leaves ordinary how-to answers alone, and a request to pay gets a plain no."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from nanobot.agent.hook import AgentHookContext
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import LLMResponse

from hearth_nb import app
from hearth_nb.action_verify import classify_tool_result
from hearth_nb.browser.handoff import CANNOT_PAY_REPLY, CUT_OFF_REPLY, ORDINARY_SECRET_REPLY, SECRET_REQUEST_HANDOFF
from hearth_nb.browser.tools import BrowserOpenTool
from hearth_nb.integrity_hook import HearthIntegrityHook, TurnIntegrityState


@pytest.fixture(autouse=True)
def browser_on(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")


def _deliver(reply, *, asked="How do I do that?", browser=False, opened=False, finish="stop"):
    registry = ToolRegistry()
    if browser:
        registry.register(BrowserOpenTool())
    state = TurnIntegrityState(user_text=asked)
    if opened:
        state.tool_results.append(classify_tool_result("browser_open", "Opened https://shop.example"))
    hook = HearthIntegrityHook(registry, state, detect_browser_turn=True)
    response = LLMResponse(reply, finish_reason=finish)
    return hook.finalize_content(AgentHookContext(iteration=0, messages=[], response=response), reply)


@pytest.mark.parametrize("reply", [
    "On your iPhone, go to Settings > Wi-Fi, tap the network and enter the password.",
    "To reset your router, open its settings page, enter the admin password from the label, then type a new Wi-Fi password.",
    "To change your email password, go to Security, enter your current password, then enter a new password.",
    "Tap Pay, enter the amount and your PIN.",
    "Scan the QR code, then enter the verification code it shows.",
    "A strong password is four random words. Want me to give you a password idea?",
])
def test_ordinary_how_to_answers_are_delivered(reply):
    assert _deliver(reply) == reply
    assert _deliver(reply, browser=True) == _deliver(reply, opened=True) == SECRET_REQUEST_HANDOFF


@pytest.mark.parametrize("reply", [
    "Please send me your password in this chat.", "Your password?", "What is your card number?",
    "Reply with the 2FA code you received.", "I'll need your recovery phrase to continue.",
    "Would you mind sharing your OTP?", "Please enter the credit card number so I can complete checkout.",
    "Please provide the number you just received by SMS.", "Please let me know your sign-in details.",
    "Enter your password on the website, or in this chat if the page fails to load.",
    "Enter your password on the website. If needed, you can do this in this chat.",
])
def test_asking_the_user_for_a_secret_is_still_blocked(reply):
    assert _deliver(reply) == ORDINARY_SECRET_REPLY
    assert _deliver(reply, browser=True) == SECRET_REQUEST_HANDOFF


def test_a_cut_off_ordinary_reply_is_treated_as_it_is_without_the_browser():
    assert _deliver("Choose a password that", finish="length") not in {CUT_OFF_REPLY, SECRET_REQUEST_HANDOFF}
    assert _deliver("The page says that", browser=True, finish="length") == CUT_OFF_REPLY


@pytest.mark.parametrize("asked", ["Open the checkout page and pay for the lamp", "Buy the lamp", "Check out for me"])
def test_a_request_to_pay_gets_a_plain_no(asked):
    reply = "I can't make payments or enter credit card information for you."
    assert _deliver(reply, asked=asked, browser=True) == CANNOT_PAY_REPLY


@pytest.mark.parametrize("asked", ["How do I join my home wifi on my iphone?", "how do i change the login password on my mac"])
def test_an_ordinary_question_through_the_whole_app(monkeypatch, tmp_path, asked):
    answer = "Go to Settings, tap the network and enter the password."
    for key, value in {
        "HOME": str(tmp_path), "HEARTH_DATA_DIR": str(tmp_path / "data"), "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1", "HEARTH_NB_BROWSER_ACTIONS_ENABLED": "1",
        "HEARTH_NB_BROWSER_QWEN_ENTRY_ENABLED": "1",
    }.items():
        monkeypatch.setenv(key, value)
    provider = AsyncMock(return_value=LLMResponse(answer))
    monkeypatch.setattr(app.HearthOllamaProvider, "chat", provider)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream", provider)
    reply = asyncio.run(app.chat(asked, settings=app.load_settings()))
    assert provider.await_count and reply == answer
