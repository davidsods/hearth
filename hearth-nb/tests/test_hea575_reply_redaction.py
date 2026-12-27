"""HEA-575: replies keep the answer the owner asked for; credentials, logs and traces stay masked."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from hearth_nb import secret_redaction as sr
from hearth_nb.channels.telegram import _SecretLogFilter
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.recall import _clean
from hearth_nb.thread_history import ThreadHistory
from hearth_nb.tracing import Redactor
from hearth_nb.turn_policy import user_message_requests_stub_capability

CONTACT = "Call (555) 010-2233 or +15550102233, or email front.desk@harbor.example."
LONG = "a1b2c3d4e5f6a7b8c9d0"


@pytest.mark.parametrize("text", [
    CONTACT,
    "To reset your password: open Settings.",
    "Verification token: HX-1",
    "**Verification token:** HEARTH-HEA284-P2-TOKEN",
    "The guest Wi-Fi password: maple2024",
    "Your secret: use less salt.",
    "API key: open the developer page to create one.",
    "She was the standard bearer for the team.",
])
def test_reply_keeps_the_answer(text: str) -> None:
    assert finalize_turn_reply("What does the page say?", text, tool_results=()) == text


@pytest.mark.parametrize(("text", "secret"), [
    ("Bot 123456789:AAFakeTestTokenForRedactionOnlyxxxx", "AAFakeTestTokenForRedactionOnlyxxxx"),
    ("Bearer synthetic-fixture-value", "synthetic-fixture-value"),
    ("Google ya29.fake-access-token", "ya29.fake-access-token"),
    ("GOCSPX-fakefixture", "GOCSPX-fakefixture"),
    ("tvly-fakefixture0000", "tvly-fakefixture0000"),
    ("HEARTH_BOT_TOKEN=abc", "abc"),
    ("HEARTH_TELEGRAM = fixture", "fixture"),
    ("password=hunter2", "hunter2"),
    ("token=<hunter2>", "hunter2"),
    ("password=hun*ter'2", "ter'2"),
    ("https://x.example/a?api_key=short", "short"),
    (f"Token: {LONG}", LONG),
    (f"**Password:** `{LONG}`", LONG),
    ("API key: sk-test-fixture", "sk-test-fixture"),
    ("api_key: fixture-0001", "fixture-0001"),
    ('{"secret": "ghp_fixturevalue"}', "ghp_fixturevalue"),
    ("Secret: 0f8fad5b-d9cb-469f-a165-70867728950e", "70867728950e"),
])
def test_reply_masks_credentials(text: str, secret: str) -> None:
    shown = finalize_turn_reply("What does the page say?", text, tool_results=())
    assert secret not in shown and "REDACTED" in shown


def test_reply_masks_registered_secret_without_any_label() -> None:
    sr.register_exact_secret("plain words")
    try:
        assert sr.redact_reply("It says plain words here.") == "It says <REDACTED> here."
    finally:
        sr.unregister_exact_secret("plain words")


def test_logs_and_traces_still_mask_contact_details_and_labels() -> None:
    text = f"{CONTACT} Verification token: HX-1"
    record = logging.LogRecord("t", logging.INFO, __file__, 1, text, None, None)
    _SecretLogFilter(()).filter(record)
    for masked in (record.getMessage(), Redactor().text(text), sr.redact_secrets(text)):
        assert not any(part in masked for part in ("010-2233", "5550102233", "front.desk", "HX-1"))


@pytest.mark.parametrize("tool_outputs", [None, [CONTACT]])
def test_stored_history_keeps_contact_details_for_follow_ups(tmp_path: Path, tool_outputs: list[str] | None) -> None:
    history = ThreadHistory(tmp_path, "1", num_ctx=32768)
    history.append("What's the number?", f"{CONTACT} token={LONG}", tool_outputs=tool_outputs)
    stored = str(history.messages(8000))
    assert "(555) 010-2233" in stored and "front.desk@harbor.example" in stored
    assert LONG not in stored


def test_recalled_mail_keeps_contact_details() -> None:
    assert _clean(CONTACT) == CONTACT


@pytest.mark.parametrize(("text", "stub"), [
    ("What is the shop's email address?", False),
    ("Find Harbor Bikes' phone number and email on their site.", False),
    ("Give me the e-mail or phone number for the front desk.", False),
    ("Send an email to the email address on that page.", True),
    ("Email Sam the shop's phone number.", True),
    ("Search my email for the shop's email address.", True),
    ("Look in my inbox for the shop's email address.", True),
])
def test_asking_for_an_email_address_is_not_a_mail_request(
    monkeypatch: pytest.MonkeyPatch, text: str, stub: bool
) -> None:
    for flag in ("HEARTH_NB_MAIL_READ_ENABLED", "HEARTH_NB_CONTACTS_ENABLED"):
        monkeypatch.delenv(flag, raising=False)
    assert user_message_requests_stub_capability(text) is stub
