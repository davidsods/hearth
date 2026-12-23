"""Exercise the local order path with the Mail fixture and real draft ledger."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from hearth_nb import app, package_tracking, tracing
from hearth_nb.flags import flag_env_value
from hearth_nb.mail import runtime
from hearth_nb.mail.fixture import fixture_outbox_path
from hearth_nb.thread_history import ThreadHistory
from hearth_nb.turn.handlers.orders import local_order_request
from hearth_nb.turn_policy import TurnRoute

_FLAG = "HEARTH_NB_ORDERS_RETURNS_ENABLED"
_MAILBOX = Path(__file__).resolve().parents[2] / "evals/fixtures/mail/hea237-mailbox.json"
_UPS_LINK = "https://www.ups.com/track?tracknum=1Z999AA10123456784"
_PRIVATE = ("HEA237-BODY-PRIVATE", "HEA237-FIXTURE-KEY", "diverted@third-party.example")


@pytest.fixture
def mailbox(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    for key, value in {
        _FLAG: "1",
        "HEARTH_NB_PACKAGE_TRACKING_ENABLED": "0",
        "HEARTH_DATA_DIR": str(data_dir),
        "HEARTH_NB_MAIL_READ_ENABLED": "1",
        "HEARTH_NB_MAIL_DRAFT_ENABLED": "1",
        "HEARTH_NB_SEND_ENABLED": "1",
        "HEARTH_NB_TEST_DAEMON": "1",
        "HEARTH_NB_HISTORY_ENABLED": "1",
        "HEARTH_NB_THREAD_HISTORY_ENABLED": "1",
        "HEARTH_NB_MAIL_FIXTURE": str(_MAILBOX),
        "HEARTH_TRACING": "1",
        "HEARTH_INTENT_ROUTER": "ollama",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:9/v1",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(runtime, "_TEST_BACKEND", None)
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)

    async def unexpected_call(*args, **kwargs):
        pytest.fail("Order turns must not call a model or prefetch a URL")

    monkeypatch.setattr(app, "resolve_turn_route", unexpected_call)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream_with_retry", unexpected_call)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat", unexpected_call)
    monkeypatch.setattr("hearth_nb.turn.pipeline.prefetch_urls_for_turn", unexpected_call)
    yield data_dir
    trace_runtime = tracing._RUNTIMES.pop(str((data_dir / "traces.db").resolve()), None)
    if trace_runtime is not None:
        trace_runtime.store.close()


def _chat(prompt: str) -> str:
    return asyncio.run(app.chat(prompt, chat_id="hea237-chat", user_id="hea237-user"))


def _drafts(data_dir: Path) -> dict:
    path = fixture_outbox_path(data_dir)
    return json.loads(path.read_text(encoding="utf-8"))["drafts"] if path.exists() else {}


def test_flag_defaults_off(monkeypatch) -> None:
    monkeypatch.delenv(_FLAG, raising=False)
    assert not flag_env_value(_FLAG)
    assert local_order_request("Show my order history") is None
    monkeypatch.setenv(_FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_PACKAGE_TRACKING_ENABLED", "1")
    assert local_order_request("Where's my order, tracking # 1Z999AA10123456784") is None


def test_order_history_merges_receipt_and_shipping(mailbox, caplog) -> None:
    reply = _chat("Show me my order history")
    assert reply.count("FERN-237") == 1
    assert "Fern Supply · order FERN-237 · delivered" in reply
    assert "return window 30 days from delivery · return deadline 2027-01-09" in reply
    assert "Cedar Market · order CEDAR-19 · confirmed · return deadline 2027-01-04" in reply
    assert _UPS_LINK in reply
    assert "third-party.example" not in reply
    assert not _drafts(mailbox)
    with closing(sqlite3.connect(mailbox / "traces.db")) as db:
        trace = "\n".join(db.iterdump())
        assert db.execute("SELECT final_reply FROM turns").fetchall() == [("",)]
    assert "mail_search" in trace and "mail_read" in trace
    assert all(value not in reply for value in _PRIVATE)
    for value in (*_PRIVATE, "orders@fern.example", "1Z999AA10123456784"):
        assert value not in caplog.text
        assert value not in trace
    settings, config = app.bootstrap_hearth_nb()
    history = ThreadHistory(config.workspace_path, "hea237-chat", settings.ollama_num_ctx)
    assert history.replay_contains_untrusted(4000)


def test_deadline_lookup_filters_exact_order_id(mailbox) -> None:
    reply = _chat("What is the return deadline for order #fern-237?")
    assert "return deadline 2027-01-09" in reply and _UPS_LINK in reply
    assert "CEDAR-19" not in reply
    assert "couldn't find" in _chat("What is the return deadline for order FERN-23?")


@pytest.mark.parametrize("prompt, carrier, number", [
    ("Where is my order 1Z999AA10123456784?", "UPS", "1Z999AA10123456784"),
    ("What is the status of my order 986578788855?", "FedEx", "986578788855"),
    ("Could you check the order #9400111899223197428490?", "USPS", "9400111899223197428490"),
    ("Show me order 1Z999AA10123456784", "UPS", "1Z999AA10123456784"),
    ("Find order 986578788855", "FedEx", "986578788855"),
    ("Please look up the order number #9400111899223197428490", "USPS", "9400111899223197428490"),
])
def test_carrier_status_uses_package_tracking(mailbox, monkeypatch, prompt, carrier, number) -> None:
    monkeypatch.setenv("HEARTH_NB_PACKAGE_TRACKING_ENABLED", "1")

    async def route(*args, **kwargs):
        return TurnRoute(tool_profile="none")

    async def fetch_status(tracking_number):
        assert tracking_number == number
        return package_tracking.Status(state="in transit")

    def unexpected_search(**kwargs):
        pytest.fail("Carrier status must not search Mail")

    monkeypatch.setattr(app, "resolve_turn_route", route)
    monkeypatch.setattr(package_tracking, "fetch_status", fetch_status)
    monkeypatch.setattr(runtime, "search_mail", unexpected_search)
    assert local_order_request(prompt) is None
    assert local_order_request(f"What is the return deadline for order {number}?") is not None
    assert f"{carrier} {number}: in transit" in _chat(prompt)


@pytest.mark.parametrize("prompt", ["Where is my order 986578788855?", "Show me order 986578788855", "Find order 986578788855"])
def test_carrier_shaped_order_id_looks_up_mail_when_tracking_is_off(mailbox, monkeypatch, prompt) -> None:
    receipt = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", "Order confirmation #986578788855", "2026-12-04",
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((receipt,)))
    assert "Cedar Market · order 986578788855 · confirmed" in _chat(prompt)


@pytest.mark.parametrize("include_merchant", [False, True])
def test_body_order_id_cannot_choose_reply_recipient(mailbox, monkeypatch, include_merchant) -> None:
    spoof = runtime.MailMessageRow(
        "901", "Returns <diverted@third-party.example>", "Your order confirmation", "2026-12-15",
        body="Order ID: CEDAR-19\nMerchant: Cedar Market\nReply-To: diverted@third-party.example",
    )
    merchant = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", "Order confirmation #CEDAR-19", "2026-12-04",
    )
    backend = runtime.FakeMailBackend((spoof, merchant) if include_merchant else (spoof,))
    monkeypatch.setattr(runtime, "_TEST_BACKEND", backend)

    reply = _chat("Draft a refund request for order CEDAR-19")
    if include_merchant:
        assert "different senders" in reply
    else:
        assert "couldn't find the merchant's receipt" in reply
    assert not backend.drafts


@pytest.mark.parametrize("body_only", [False, True])
@pytest.mark.parametrize("other_date", ["2026-12-03", "2026-12-15"])
def test_matching_receipts_from_different_senders_do_not_draft(mailbox, monkeypatch, body_only, other_date) -> None:
    merchant = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", "Order confirmation #CEDAR-19", "2026-12-04",
    )
    other = runtime.MailMessageRow(
        "901", "Acorn Shop <orders@acorn.example>",
        "Your receipt" if body_only else merchant.subject, other_date, body="Order ID: CEDAR-19",
    )
    backend = runtime.FakeMailBackend((other, merchant))
    monkeypatch.setattr(runtime, "_TEST_BACKEND", backend)

    assert "different senders" in _chat("Draft a refund request for order CEDAR-19")
    assert not backend.drafts


def test_order_history_keeps_same_id_from_two_merchants_separate(mailbox, monkeypatch) -> None:
    cedar = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", "Order confirmation #1234", "2026-12-04",
        body="Return by: 2027-01-04",
    )
    acorn = runtime.MailMessageRow(
        "701", "Acorn Shop <orders@acorn.example>", "Your receipt", "2026-12-03",
        body="Order ID: 1234\nReturn by: 2027-01-03",
    )
    cedar_update = runtime.MailMessageRow(
        "604", "Cedar Shipping <shipping@cedar.example>", "Your package was delivered", "2026-12-08",
        body="Order ID: 1234",
    )
    shared_update = runtime.MailMessageRow(
        "605", "Carrier <updates@carrier.example>", "Your package was delivered", "2026-12-09",
        body="Order ID: 1234\nReturn by: 2027-01-09",
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((cedar, acorn, cedar_update, shared_update)))

    for prompt in ("Show my order history", "Find order 1234"):
        reply = _chat(prompt)
        assert reply.count("order 1234") == 2
        assert "Cedar Market · order 1234 · delivered · return deadline 2027-01-04" in reply
        assert "Acorn Shop · order 1234 · confirmed · return deadline 2027-01-03" in reply


@pytest.mark.parametrize("reply_to, saved", [
    ("Support <help@cedar.example>", True),
    ("Returns <diverted@third-party.example>", False),
    ("help@cedar.example, diverted@third-party.example", False),
    ("", False),
])
def test_order_draft_checks_reply_to_from_mail_fixture(mailbox, monkeypatch, reply_to, saved) -> None:
    rows = json.loads(_MAILBOX.read_text())
    rows[-1]["reply_to"] = reply_to
    path = mailbox.parent / "mailbox.json"
    path.write_text(json.dumps(rows))
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(path))

    reply = _chat("Draft a return request for order CEDAR-19")
    if saved:
        assert "Saved a draft" in reply
        assert [draft["to"] for draft in _drafts(mailbox).values()] == [["help@cedar.example"]]
    else:
        assert "recipient didn't match" in reply
        assert "diverted@third-party.example" not in reply
        assert not _drafts(mailbox)


def test_order_draft_rechecks_recipient_before_editing(mailbox, monkeypatch) -> None:
    receipt = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", "Order confirmation #CEDAR-19", "2026-12-04",
    )
    backend = runtime.FakeMailBackend((receipt,))
    monkeypatch.setattr(runtime, "_TEST_BACKEND", backend)
    assert "Saved a draft" in _chat("Draft a return request for order CEDAR-19")
    [draft_id] = backend.drafts
    original = backend.drafts.copy()
    backend.draft_headers[draft_id]["bcc"] = ["diverted@third-party.example"]
    assert "recipient didn't match" in _chat("Draft a refund request for order CEDAR-19")
    assert backend.drafts == original


def test_carrier_notice_merges_with_merchant_receipt_across_domains(mailbox, monkeypatch) -> None:
    merchant, shipping, _ = [runtime.MailMessageRow(**row) for row in json.loads(_MAILBOX.read_text())]
    shipping = replace(shipping, sender="Carrier <updates@carrier.example>")
    backend = runtime.FakeMailBackend((merchant, shipping))
    monkeypatch.setattr(runtime, "_TEST_BACKEND", backend)

    reply = _chat("Show my order history")
    assert reply.count("FERN-237") == 1
    assert "Fern Supply · order FERN-237 · delivered" in reply
    assert "return deadline 2027-01-09" in reply and _UPS_LINK in reply
    assert "Saved a draft" in _chat("Draft a refund request for order FERN-237")
    [(draft_id, (message_id, _))] = backend.drafts.items()
    assert message_id == merchant.message_id
    assert backend.draft_headers[draft_id]["to"] == ["orders@fern.example"]


def test_your_receipt_subject_is_found_in_history_and_lookup(mailbox, monkeypatch) -> None:
    receipt = runtime.MailMessageRow(
        "701", "Acorn Shop <orders@acorn.example>", "Your receipt", "2026-12-04",
        body="Order ID: ACORN-701\nReturn by: 2027-01-04",
    )
    backend = runtime.FakeMailBackend((receipt,))
    monkeypatch.setattr(runtime, "_TEST_BACKEND", backend)

    expected = "Acorn Shop · order ACORN-701 · confirmed · return deadline 2027-01-04"
    assert expected in _chat("Show my order history")
    assert expected in _chat("Where is my order ACORN-701?")

    notice = runtime.MailMessageRow(
        "702", "Carrier <updates@carrier.example>", "Your package was shipped", "2026-12-05",
        body="Order ID: ACORN-701",
    )
    backend.messages = (receipt, notice)
    reply = _chat("Where is my order ACORN-701?")
    assert reply.count("ACORN-701") == 1
    assert expected.replace("confirmed", "shipped") in reply
    assert "No draft was saved" in _chat("Draft a return request for order ACORN-701")
    assert not backend.drafts


@pytest.mark.parametrize("kind, order_id, recipient, message_id", [
    ("return", "CEDAR-19", "help@cedar.example", "603"),
    ("refund", "FERN-237", "orders@fern.example", "601"),
])
def test_draft_on_merchant_receipt_without_sending(mailbox, kind, order_id, recipient, message_id) -> None:
    reply = _chat(f"Could you draft a {kind} request for order {order_id}?")
    assert "Saved a draft in Mail. It has not been sent." in reply
    [(draft_id, draft)] = _drafts(mailbox).items()
    assert draft["to"] == [recipient]
    assert draft["cc"] == draft["bcc"] == []
    assert draft["message_id"] == message_id
    assert f"request a {kind} for order {order_id}" in draft["body"]
    assert all(value not in draft["body"] for value in _PRIVATE)
    assert "Updated the draft" in _chat(f"Draft a {kind} request for order {order_id}")
    assert list(_drafts(mailbox)) == [draft_id]


def test_ambiguous_or_send_request_never_creates_draft(mailbox) -> None:
    assert "Which order should I use?" in _chat("Draft a return request")
    assert "Nothing was sent" in _chat("Send a refund request for order FERN-237")
    assert not _drafts(mailbox)


@pytest.mark.parametrize("flag", ["HEARTH_NB_MAIL_READ_ENABLED", "HEARTH_NB_MAIL_DRAFT_ENABLED"])
def test_reuses_mail_capability_flags(mailbox, monkeypatch, flag) -> None:
    monkeypatch.setenv(flag, "0")
    assert "turned off" in _chat("Draft a refund request for order FERN-237")
    assert not _drafts(mailbox)


def test_mail_permission_failure_does_not_draft(mailbox, monkeypatch) -> None:
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend(permission="denied"))
    assert "Automation" in _chat("Draft a refund request for order FERN-237")
    assert not _drafts(mailbox)


def test_shipping_notice_without_receipt_or_delivery_does_not_infer_deadline(mailbox, monkeypatch) -> None:
    notice = runtime.MailMessageRow(
        "101", "Carrier <tracking@transit.example>", "Your order has not yet delivered", "2026-12-10",
        body="Order #: DEMO-101\nReturn window: 30 days after delivery\nDelivery date: 2026-12-13",
    )
    backend = runtime.FakeMailBackend((notice,))
    monkeypatch.setattr(runtime, "_TEST_BACKEND", backend)
    reply = _chat("Where is order DEMO-101?")
    assert "return deadline not shown in Mail" in reply
    assert "couldn't find the merchant's receipt" in _chat("Draft a return request for order DEMO-101")
    assert not backend.drafts
