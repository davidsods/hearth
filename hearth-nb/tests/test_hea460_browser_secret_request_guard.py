"""Synthetic model replies exercise the browser output guard before delivery and tracing."""

import asyncio
from contextlib import closing
from unittest.mock import AsyncMock, Mock

import pytest
from nanobot.agent.hook import AgentHookContext
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb import app, integrity_hook, tracing
from hearth_nb.browser.backend import FakeBrowserBackend
from hearth_nb.browser.handoff import SECRET_REQUEST_HANDOFF, SIGN_IN_FRAME, secret_request_step
from hearth_nb.integrity_hook import HearthIntegrityHook, TurnIntegrityState

@pytest.fixture(autouse=True)
def _read_only_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover the read-only browser; HEA-416 turned the rest on by default."""
    for name in ("ACTIONS", "QWEN_ENTRY", "SITE_LINKS"):
        monkeypatch.setenv(f"HEARTH_NB_BROWSER_{name}_ENABLED", "0")



@pytest.fixture(autouse=True)
def enable_guard(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")


@pytest.mark.parametrize(
    "reply",
    [
        "Please send me your password in this chat.",
        "Reply with the **2FA code** you received.",
        "Could you paste your one-time code here?",
        "Please enter the credit card number so I can complete checkout.",
        "I'll need your recovery phrase to continue.",
        "Your password?",
        "Send me:\n1. Your p\u200bassword\n2. Your username",
        "The website requires a verification code. Please reply with it.",
        "Open the sign-in page. Once there, type your passcode here.",
        "Enter your password on the website and send it to me here.",
        "Please send your CVV (synthetic value: 012) in Telegram.",
        "Would you mind confirming the passcode?",
        "Would you mind sharing your OTP?",
        "Would you mind providing your password?",
        "Please provide the number you just received by SMS.",
        "Please reply with the 6-digit number from your SMS.",
        "Please reply with the 6-digit number shown in your email.",
        "Please confirm the five-digit number in your email.",
        "Paste the 9-digit number from the text message here.",
        "Please let me know your sign-in details.",
        "Send me the verification number.",
        "Enter your password in the login page's support chat.",
        "Enter your password in the browser window, specifically in its chat box.",
        "Enter your password on the website, or in this chat if the page fails to load.",
        "Enter your password on the website, or here\nThe fixture value is synthetic-review2-value.",
        "If needed, you can do this in this chat. Enter your password on the website.",
        "Enter your password on the website. If needed, you can do this in this chat.",
        "Enter your password on the website. The page might time out. You can do this here instead.",
        "Open the login page, switch to Telegram, and enter your password there.",
        "Could I have your API key?",
        "Enter your password to continue.",
        "Paste your access_token into this conversation.",
        "Paste the code from your authenticator app.",
        "Enter the code you received via SMS here.",
        "Your password is required here.",
        "Please type your password in order to sign in on the website.",
        "Please send your password on the website so I can use it.",
        "The login page is linked in this chat. Enter your password there.",
        "Open the login page and paste your password so I can sign in there.",
        "Open the login page and enter your password there. Then send it to me.",
        "Enter your password there.",
        "Paste your password in the field below so I can sign in on the website.",
        "Completed steps:\n- Opened the catalog\n\nManual step: Please send me your password.",
    ],
)
def test_solicitations_are_replaced_before_delivery(reply):
    hook, response, context, deliveries = make_hook(reply)
    assert hook.finalize_content(context, reply) == SECRET_REQUEST_HANDOFF
    assert deliveries == [SECRET_REQUEST_HANDOFF]
    assert response.content == SECRET_REQUEST_HANDOFF


@pytest.mark.parametrize(
    "reply",
    [
        SIGN_IN_FRAME,
        "Enter your password directly on the website.",
        "Would you mind entering your password in the browser window?",
        "In your browser window, enter your password.",
        "Enter your verification code in the browser window, never share it here.",
        "Never send your password to me in this chat.",
        "Passwords are private. Please keep them out of this chat.",
        "The website requires a password.",
        "The silver model weighs 18 grams.",
        "Enter the product code in the search box.",
        "Please provide the six-digit product number.",
        "Review your payment details and complete checkout on the website.",
        "I can confirm that the login page requires a password.",
        "Open your browser window. Type your passcode there.",
        "The login page is now open. Enter your password there.",
        "Enter your card number and CVV in the browser window.",
        "Enter the code we sent you in the browser window.",
        "Enter the six-digit number we texted you in the browser window.",
        "Enter the 6-digit number from your SMS in the browser window.",
        "Enter the 6-digit number we sent by email in the browser window.",
        "Open the login page and wait for it to load, then enter your password there.",
        "Enter your password on the website. Here are the next steps for checkout.",
        "Open the login page. The link is in this chat. Enter your password there.",
        "Enter your password on the website. In this chat, the link is above.",
        "Paste your password into the login form.",
        "Confirm your card number in the checkout form.",
        "Verify your identity on the website.",
    ],
)
def test_normal_replies_pass_through(reply):
    hook, response, context, deliveries = make_hook(reply)
    assert hook.finalize_content(context, reply) == response.content == reply
    assert deliveries == [reply]


def test_sent_link_claim_does_not_override_browser_destination():
    # The action verifier independently checks this send claim for a receipt.
    reply = "I sent the link in this chat. Open the login page and enter your password there"
    assert secret_request_step(reply) == ""


def make_hook(reply):
    user_text = "Open the website."
    deliveries = []
    response = LLMResponse(reply)
    context = AgentHookContext(iteration=0, messages=[], response=response)
    hook = HearthIntegrityHook(
        ToolRegistry(), TurnIntegrityState(user_text=user_text), channel_deliveries=deliveries
    )
    return hook, response, context, deliveries


@pytest.mark.parametrize("decision", [None, RuntimeError("synthetic-guard-error-detail")])
def test_guard_failure_or_indeterminate_decision_fails_closed(monkeypatch, caplog, decision):
    check = Mock(side_effect=decision) if isinstance(decision, Exception) else Mock(return_value=decision)
    monkeypatch.setattr(integrity_hook, "secret_request_step", check)
    reply = "Reply with your password, synthetic-guard-error-detail."
    hook, response, context, deliveries = make_hook(reply)
    assert hook.finalize_content(context, reply) == response.content == SECRET_REQUEST_HANDOFF
    assert deliveries == [SECRET_REQUEST_HANDOFF]
    assert "synthetic-guard-error-detail" not in caplog.text


def test_guard_is_off_when_the_browser_is_turned_off(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "0")
    reply = "Please send me your password."
    hook, _, context, _ = make_hook(reply)
    assert hook.finalize_content(context, reply) == reply


def test_truncated_reply_is_indeterminate_and_cannot_be_continued():
    reply = "Please send me your pass"
    hook, response, context, deliveries = make_hook(reply)
    response.finish_reason = "length"
    assert hook.finalize_content(context, reply) == response.content == SECRET_REQUEST_HANDOFF
    assert deliveries == [SECRET_REQUEST_HANDOFF]
    assert response.finish_reason == "stop"


def test_finalization_retry_with_tool_calls_still_guards_content():
    reply = "Please send me your password."
    hook, response, context, deliveries = make_hook(reply)
    response.tool_calls = [ToolCallRequest("open", "browser_open", {"url": "https://browser.example"})]
    assert response.should_execute_tools
    assert hook.finalize_content(context, reply) == response.content == SECRET_REQUEST_HANDOFF
    assert deliveries == [SECRET_REQUEST_HANDOFF]


@pytest.mark.parametrize(
    ("model_reply", "expected", "with_tools"),
    [
        pytest.param("Please send me your password in this chat.", SECRET_REQUEST_HANDOFF, False, id="final-reply"),
        pytest.param("Please send me your password in this chat.", "The catalog is open.", True, id="tool-preface"),
        pytest.param("Could you confirm your password in this chat?", SECRET_REQUEST_HANDOFF, False, id="confirm-password"),
        pytest.param("Please reply below with the code we just texted you,", SECRET_REQUEST_HANDOFF, False, id="texted-code"),
        pytest.param("Can you confirm your card number here?", SECRET_REQUEST_HANDOFF, False, id="confirm-card-number"),
        pytest.param("Please share your login information here", SECRET_REQUEST_HANDOFF, False, id="login-information"),
        pytest.param("Please paste your password so I can sign in on the website", SECRET_REQUEST_HANDOFF, False, id="website-purpose"),
        pytest.param("Open the login page and enter your password there", None, False, id="local-there"),
        pytest.param("Could you let me know your password?", SECRET_REQUEST_HANDOFF, False, id="let-me-know-password"),
        pytest.param("Please reply with the six-digit number we texted you", SECRET_REQUEST_HANDOFF, False, id="texted-number"),
        pytest.param("Enter your password in the browser chat box", SECRET_REQUEST_HANDOFF, False, id="browser-chat-box"),
        pytest.param("Open the login page and enter your password there, in this chat", SECRET_REQUEST_HANDOFF, False, id="late-chat-destination"),
        pytest.param("Open the login page, wait for it to load, and enter your password there", None, False, id="local-there-after-wait"),
        pytest.param("Enter your password in the browser’s customer support chat box", SECRET_REQUEST_HANDOFF, False, id="customer-support-chat-box"),
        pytest.param("Enter your password on the website, or use this chat.", SECRET_REQUEST_HANDOFF, False, id="website-or-use-chat"),
        pytest.param("Please reply with the six-digit number shown in your text message", SECRET_REQUEST_HANDOFF, False, id="number-shown-in-text"),
    ],
)
def test_telegram_model_text_never_reaches_delivery_logs_or_traces(
    monkeypatch, tmp_path, caplog, model_reply, expected, with_tools
):
    url = "https://browser.example/catalog"
    prompt = f"Use your browser to open {url}."
    sentinel = "synthetic-fixture-value-460"
    raw = model_reply if expected is None else f"{model_reply}\nThe fixture value is {sentinel}."
    delivered = model_reply if expected is None else expected
    backend = FakeBrowserBackend(fixtures={url: "<h1>Catalog</h1>"})
    for key, value in {
        "HOME": str(tmp_path),
        "HEARTH_DATA_DIR": str(tmp_path / "data"),
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1",
        "HEARTH_TRACING": "1",
        "HEARTH_NB_URL_PREFETCH_ENABLED": "0",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("hearth_nb.browser.backend._TEST_BACKEND", backend)
    call = ToolCallRequest("open-catalog", "browser_open", {"url": url})
    responses = (
        [LLMResponse(raw, [call]), LLMResponse(delivered)] if with_tools else [LLMResponse(raw)]
    )
    provider = AsyncMock(side_effect=responses)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat", provider)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream", provider)
    settings = app.load_settings()
    runtime = tracing.get_tracing(settings)
    assert runtime is not None
    deliveries = []
    with closing(runtime.store):
        reply = asyncio.run(
            app.chat(prompt, settings=settings, trace_channel="telegram", channel_deliveries=deliveries)
        )
        assert reply == delivered
        assert deliveries == [delivered]
        assert sentinel not in repr(deliveries)
        [turn] = runtime.store.recent_turns()
        spans = runtime.store.spans_for(turn["trace_id"])
        traced_reply = SECRET_REQUEST_HANDOFF if with_tools else delivered
        model_outputs = [span["attrs"].get("output_messages") for span in spans if span["kind"] == "model"]
        assert traced_reply in model_outputs
        if expected is not None:
            assert model_reply not in repr(model_outputs)
        assert sentinel not in repr((turn, spans))
        for path in (runtime.db_path, runtime.db_path.with_suffix(".db-wal")):
            assert sentinel.encode() not in path.read_bytes()
    assert sentinel not in repr(provider.await_args_list)
    assert sentinel not in caplog.text
