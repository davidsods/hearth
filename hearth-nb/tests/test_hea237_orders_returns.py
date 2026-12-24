"""Exercise read-only order and tracking routing with synthetic Mail."""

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


async def _no_tools_route(*args, **kwargs):
    return TurnRoute(tool_profile="none")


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
    assert not fixture_outbox_path(mailbox).exists()
    with closing(sqlite3.connect(mailbox / "traces.db")) as db:
        trace = "\n".join(db.iterdump())
        assert db.execute("SELECT final_reply FROM turns").fetchall() == [("",)]
    assert "mail_search" in trace and "mail_read" in trace
    assert "draft_reply" not in trace and "send_email" not in trace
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


@pytest.mark.parametrize("enabled", ["0", "1"])
def test_return_deadline_and_when_should_i_return(mailbox, monkeypatch, enabled) -> None:
    monkeypatch.setenv("HEARTH_NB_PACKAGE_TRACKING_ENABLED", enabled)
    receipt = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", "Order confirmation #CEDAR-19", "2026-12-04",
        body="Order ID: CEDAR-19\nReturn by January 4, 2027",
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((receipt,)))
    assert "return deadline 2027-01-04" in _chat("What is my return deadline?")
    assert "return deadline 2027-01-04" in _chat("What is the return deadline?")
    reply = _chat("When should I return order CEDAR-19?")
    assert "CEDAR-19 · confirmed · return deadline 2027-01-04" in reply
    assert "FERN-237" not in reply


@pytest.mark.parametrize("suffix", ["", ".  "])
@pytest.mark.parametrize("label, status", [
    ("Return status", "return received"),
    ("Return status", "return approved"),
    ("Return status", "refund pending"),
    ("Refund status", "refund pending"),
])
def test_return_status_uses_the_latest_update_from_mail(mailbox, monkeypatch, label, status, suffix) -> None:
    receipt = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", "Order confirmation #CEDAR-19", "2026-12-04",
        body="Return by January 4, 2027",
    )
    shipping = replace(receipt, message_id="604", subject="Order #CEDAR-19 delivered", date="2026-12-05", body="")
    returned = replace(
        receipt, message_id="605", subject="Return update for order #CEDAR-19", date="2026-12-10",
        body=f"{label}:  {status}{suffix}",
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((receipt, shipping, returned)))
    expected = f"Cedar Market · order CEDAR-19 · {status} · return deadline 2027-01-04"
    assert expected in _chat("What is the return status for order CEDAR-19?")
    assert expected in _chat("What is my return status?")


def test_negated_return_status_is_ignored(mailbox, monkeypatch) -> None:
    receipt = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", "Order confirmation #CEDAR-19", "2026-12-04",
    )
    update = replace(
        receipt, message_id="604", subject="Return update for order #CEDAR-19", date="2026-12-10",
        body="Return status: not refund pending.",
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((receipt, update)))

    assert "Cedar Market · order CEDAR-19 · confirmed" in _chat("What is the return status for order CEDAR-19?")


@pytest.mark.parametrize("delivery_date", ["2026-12-09", "2026-12-11"])
def test_return_and_order_statuses_use_their_latest_updates(mailbox, monkeypatch, delivery_date) -> None:
    receipt = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", "Order confirmation #CEDAR-19", "2026-12-04",
    )
    delivered = replace(receipt, message_id="604", subject="Order #CEDAR-19 delivered", date=delivery_date)
    returned = replace(
        receipt, message_id="605", subject="Return update for order #CEDAR-19", date="2026-12-10",
        body="Return status: refund pending",
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((receipt, delivered, returned)))

    assert "Cedar Market · order CEDAR-19 · refund pending" in _chat("What is the return status for order CEDAR-19?")
    assert "Cedar Market · order CEDAR-19 · refund pending" in _chat("What is my return status?")
    assert "Cedar Market · order CEDAR-19 · delivered" in _chat("What is the status of order CEDAR-19?")


def test_lookup_reuses_mail_read_flag(mailbox, monkeypatch) -> None:
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "0")
    assert "Mail reading is turned off" in _chat("Show my order history")


def test_mail_permission_failure_is_reported(mailbox, monkeypatch) -> None:
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend(permission="denied"))
    assert "Automation" in _chat("Find order FERN-237")


@pytest.mark.parametrize("prompt, carrier, number", [
    ("Where is my order, tracking #1Z999AA10123456784?", "UPS", "1Z999AA10123456784"),
    ("Where is my order number, tracking #986578788855?", "FedEx", "986578788855"),
    ("Where is my package? Tracking number 1Z999AA10123456784", "UPS", "1Z999AA10123456784"),
    ("Where is my package. Tracking number 1Z999AA10123456784", "UPS", "1Z999AA10123456784"),
    ("Tracking number - 1Z999AA10123456784", "UPS", "1Z999AA10123456784"),
    ("What is the status of my order, tracking :986578788855?", "FedEx", "986578788855"),
    ("Could you check the order, tracking number: 9400111899223197428490?", "USPS", "9400111899223197428490"),
    ("Tracking # 1Z999AA10123456784", "UPS", "1Z999AA10123456784"),
    ("Track my tracking number 1Z999AA10123456784", "UPS", "1Z999AA10123456784"),
    ("Track my order with tracking number 1Z999AA10123456784", "UPS", "1Z999AA10123456784"),
    ("Check on my order 1Z999AA10123456784", "UPS", "1Z999AA10123456784"),
])
def test_carrier_status_uses_package_tracking(mailbox, monkeypatch, prompt, carrier, number) -> None:
    monkeypatch.setenv("HEARTH_NB_PACKAGE_TRACKING_ENABLED", "1")

    async def fetch_status(tracking_number):
        assert tracking_number == number
        return package_tracking.Status(state="in transit")

    def unexpected_search(**kwargs):
        pytest.fail("Carrier status must not search Mail")

    monkeypatch.setattr(app, "resolve_turn_route", _no_tools_route)
    monkeypatch.setattr(package_tracking, "fetch_status", fetch_status)
    monkeypatch.setattr(runtime, "search_mail", unexpected_search)
    assert local_order_request(prompt) is None
    assert local_order_request(f"What is the return deadline for order {number}?") is not None
    assert f"{carrier} {number}: in transit" in _chat(prompt)


@pytest.mark.parametrize("prompt", [
    "Track my order 1Z999AA10123456784",
    "Track my order with tracking number 1Z999AA10123456784",
])
def test_package_tracking_works_without_orders(mailbox, monkeypatch, prompt) -> None:
    monkeypatch.setenv(_FLAG, "0")
    monkeypatch.setenv("HEARTH_NB_PACKAGE_TRACKING_ENABLED", "1")
    monkeypatch.setattr(app, "resolve_turn_route", _no_tools_route)

    async def fetch_status(number):
        assert number == "1Z999AA10123456784"
        return package_tracking.Status(state="in transit")

    monkeypatch.setattr(package_tracking, "fetch_status", fetch_status)
    assert "UPS 1Z999AA10123456784: in transit" in _chat(prompt)


@pytest.mark.parametrize("orders_enabled", ["0", "1"])
def test_new_tracking_label_does_not_create_a_watch(mailbox, monkeypatch, orders_enabled) -> None:
    monkeypatch.setenv(_FLAG, orders_enabled)
    monkeypatch.setenv("HEARTH_NB_PACKAGE_TRACKING_ENABLED", "1")

    async def fetch_status(number):
        return package_tracking.Status(state="in transit")

    monkeypatch.setattr(package_tracking, "fetch_status", fetch_status)
    prompt = "Tracking number - 1Z999AA10123456784 and tell me when it arrives"
    reply = asyncio.run(package_tracking.handle_package_turn(prompt, chat_id="test", data_dir=mailbox))
    assert reply is None
    assert not (mailbox / "nb" / "package_watches.sqlite").exists()


@pytest.mark.parametrize("prompt", [
    "Tracking number - 1Z999AA10123456784",
    "Check on my order 1Z999AA10123456784",
    "1Z999AA10123456784",
])
def test_tracking_status_leaves_active_watch_for_poller(mailbox, monkeypatch, prompt) -> None:
    monkeypatch.setenv("HEARTH_NB_PACKAGE_TRACKING_ENABLED", "1")
    monkeypatch.setattr(app, "resolve_turn_route", _no_tools_route)
    state = "in transit"

    async def fetch_status(number):
        assert number == "1Z999AA10123456784"
        return package_tracking.Status(state=state)

    monkeypatch.setattr(package_tracking, "fetch_status", fetch_status)
    assert "I'll check" in _chat("Tell me when 1Z999AA10123456784 is delivered")
    with closing(sqlite3.connect(mailbox / "nb" / "package_watches.sqlite")) as db:
        watched = db.execute("SELECT * FROM packages WHERE watching=1").fetchone()
        assert watched is not None
        state = "delivered"
        assert "UPS 1Z999AA10123456784: delivered" in _chat(prompt)
        assert db.execute("SELECT * FROM packages").fetchone() == watched

    alerts = []

    async def deliver(chat_id, reply):
        alerts.append((chat_id, reply))

    asyncio.run(package_tracking.check_watches(mailbox, deliver))
    asyncio.run(package_tracking.check_watches(mailbox, deliver))
    assert len(alerts) == 1
    assert alerts[0][0] == "hea237-chat" and "delivered" in alerts[0][1]


@pytest.mark.parametrize("enabled", ["0", "1"])
@pytest.mark.parametrize("prompt, number", [
    ("Where is my order 986578788855?", "986578788855"),
    ("What is the status of my order :986578788855?", "986578788855"),
    ("Could you check the order: 986578788855?", "986578788855"),
    ("Find order #986578788855", "986578788855"),
    ("Find order # 986578788855", "986578788855"),
    ("Track my order 1Z999AA10123456784", "1Z999AA10123456784"),
])
def test_labeled_order_id_looks_up_mail_with_either_flag(mailbox, monkeypatch, enabled, prompt, number) -> None:
    monkeypatch.setenv("HEARTH_NB_PACKAGE_TRACKING_ENABLED", enabled)
    receipt = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", f"Order confirmation #{number}", "2026-12-04",
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((receipt,)))
    assert f"Cedar Market · order {number} · confirmed" in _chat(prompt)


@pytest.mark.parametrize("enabled", ["0", "1"])
def test_dual_id_uses_the_order_id_when_package_tracking_cannot_handle_it(mailbox, monkeypatch, enabled) -> None:
    monkeypatch.setenv("HEARTH_NB_PACKAGE_TRACKING_ENABLED", enabled)
    prompt = "Track order CEDAR-19 with tracking number 1Z999AA10123456784"
    assert package_tracking.parse_request(prompt) is None
    reply = _chat(prompt)
    assert "Cedar Market · order CEDAR-19 · confirmed" in reply
    assert "FERN-237" not in reply


@pytest.mark.parametrize("prompt, number", [
    ("Where is my order, tracking #986578788855?", "986578788855"),
    ("Where is my order number, tracking #986578788855?", "986578788855"),
    ("Where is my package? Tracking number 1Z999AA10123456784", "1Z999AA10123456784"),
    ("Where is my package. Tracking number 1Z999AA10123456784", "1Z999AA10123456784"),
    ("Tracking number - 1Z999AA10123456784", "1Z999AA10123456784"),
    ("Tracking: 986578788855", "986578788855"),
    ("Track my tracking number 1Z999AA10123456784", "1Z999AA10123456784"),
    ("Track my order with tracking number 1Z999AA10123456784", "1Z999AA10123456784"),
])
def test_explicit_tracking_label_looks_up_mail_when_tracking_is_off(mailbox, monkeypatch, prompt, number) -> None:
    receipt = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", f"Order confirmation #{number}", "2026-12-04",
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((receipt,)))
    assert f"Cedar Market · order {number} · confirmed" in _chat(prompt)


def test_explicit_tracking_label_can_find_the_associated_order(mailbox) -> None:
    reply = _chat("Tracking number 1Z999AA10123456784")
    assert "Fern Supply · order FERN-237 · delivered" in reply
    assert "CEDAR-19" not in reply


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
        "605", "UPS <updates@ups.com>", "Your package was delivered", "2026-12-09",
        body="Order ID: 1234\nReturn by: 2027-01-09",
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((cedar, acorn, cedar_update, shared_update)))

    for prompt in ("Show my order history", "Find order 1234"):
        reply = _chat(prompt)
        assert reply.count("order 1234") == 2
        assert "Cedar Market · order 1234 · delivered · return deadline 2027-01-04" in reply
        assert "Acorn Shop · order 1234 · confirmed · return deadline 2027-01-03" in reply


def test_carrier_notice_merges_with_merchant_receipt_across_domains(mailbox, monkeypatch) -> None:
    merchant, shipping, _ = [runtime.MailMessageRow(**row) for row in json.loads(_MAILBOX.read_text())]
    shipping = replace(shipping, sender="UPS <updates@notify.ups.com>")
    backend = runtime.FakeMailBackend((merchant, shipping))
    monkeypatch.setattr(runtime, "_TEST_BACKEND", backend)

    reply = _chat("Show my order history")
    assert reply.count("FERN-237") == 1
    assert "Fern Supply · order FERN-237 · delivered" in reply
    assert "return deadline 2027-01-09" in reply and _UPS_LINK in reply


@pytest.mark.parametrize("domain, attaches", [("notify.ups.com", True), ("ups.com.example", False)])
def test_body_only_carrier_notice_is_discovered_by_sender(mailbox, monkeypatch, domain, attaches) -> None:
    receipt, shipping, _ = [runtime.MailMessageRow(**row) for row in json.loads(_MAILBOX.read_text())]
    shipping = replace(
        shipping, sender=f"UPS <updates@{domain}>", subject="Your package is in transit",
        body="Order ID: FERN-237\nShipping status: in transit\nTracking number: 1Z999AA10123456784",
    )
    backend = runtime.FakeMailBackend((receipt, shipping))
    monkeypatch.setattr(runtime, "_TEST_BACKEND", backend)
    read_ids = []
    read = backend.read_message

    def record_read(*, message_id):
        read_ids.append(message_id)
        return read(message_id=message_id)

    monkeypatch.setattr(backend, "read_message", record_read)

    for prompt in ("Show my order history", "Find order FERN-237"):
        reply = _chat(prompt)
        assert reply.count("FERN-237") == 1
        expected = "in transit" if attaches else "confirmed"
        assert f"Fern Supply · order FERN-237 · {expected}" in reply
        assert (_UPS_LINK in reply) is attaches
    assert (shipping.message_id in read_ids) is attaches
    if attaches:
        assert _UPS_LINK in _chat("Track my tracking number 1Z999AA10123456784")


def test_carrier_search_does_not_crowd_receipts_out_of_order_history(mailbox, monkeypatch) -> None:
    receipt, _, _ = [runtime.MailMessageRow(**row) for row in json.loads(_MAILBOX.read_text())]
    notices = tuple(
        runtime.MailMessageRow(str(index), "UPS <updates@ups.com>", "Notification", "2026-12-11")
        for index in range(30)
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((*notices, receipt)))
    assert "Fern Supply · order FERN-237 · confirmed" in _chat("Show my order history")


@pytest.mark.parametrize("domain, attaches", [("notify.ups.com", True), ("ups.com.example", False)])
def test_body_only_notice_below_newer_carrier_bulletins(mailbox, monkeypatch, domain, attaches) -> None:
    receipt, shipping, _ = [runtime.MailMessageRow(**row) for row in json.loads(_MAILBOX.read_text())]
    shipping = replace(
        shipping, sender=f"UPS <updates@{domain}>", subject="Your package is in transit",
        body="Order ID: FERN-237\nShipping status: in transit\nTracking number: 1Z999AA10123456784",
    )
    bulletins = tuple(
        runtime.MailMessageRow(f"bulletin-{index}", "UPS <updates@notify.ups.com>", "Service bulletin", "2026-12-11")
        for index in range(30)
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((*bulletins, shipping, receipt)))

    reply = _chat("Find order FERN-237")
    status = "in transit" if attaches else "confirmed"
    assert f"Fern Supply · order FERN-237 · {status}" in reply
    assert (_UPS_LINK in reply) is attaches


@pytest.mark.parametrize("domain", ["acorn.example", "notups.com", "ups.com.example"])
def test_cross_domain_shipping_from_another_merchant_stays_separate(mailbox, monkeypatch, domain) -> None:
    merchant, shipping, _ = [runtime.MailMessageRow(**row) for row in json.loads(_MAILBOX.read_text())]
    shipping = replace(shipping, sender=f"Acorn Shop <orders@{domain}>")
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((merchant, shipping)))

    reply = _chat("Find order FERN-237")
    assert "Fern Supply · order FERN-237 · confirmed" in reply
    assert "Acorn Shop · order FERN-237 · delivered" in reply
    assert "Fern Supply · order FERN-237 · delivered" not in reply


def test_carrier_notice_with_an_order_id_in_the_subject_stays_separate(mailbox, monkeypatch) -> None:
    merchant, shipping, _ = [runtime.MailMessageRow(**row) for row in json.loads(_MAILBOX.read_text())]
    shipping = replace(shipping, sender="UPS <updates@ups.com>", subject="Order #FERN-237 delivered")
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((merchant, shipping)))

    reply = _chat("Find order FERN-237")
    assert "Fern Supply · order FERN-237 · confirmed" in reply
    assert "UPS · order FERN-237 · delivered" in reply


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
        "702", "UPS <updates@ups.com>", "Your package was shipped", "2026-12-05",
        body="Order ID: ACORN-701",
    )
    backend.messages = (receipt, notice)
    reply = _chat("Where is my order ACORN-701?")
    assert reply.count("ACORN-701") == 1
    assert expected.replace("confirmed", "shipped") in reply


def test_shipping_notice_without_receipt_or_delivery_does_not_infer_deadline(mailbox, monkeypatch) -> None:
    notice = runtime.MailMessageRow(
        "101", "Carrier <tracking@transit.example>", "Your order has not yet delivered", "2026-12-10",
        body="Order #: DEMO-101\nReturn window: 30 days after delivery\nDelivery date: 2026-12-13",
    )
    backend = runtime.FakeMailBackend((notice,))
    monkeypatch.setattr(runtime, "_TEST_BACKEND", backend)
    reply = _chat("Where is order DEMO-101?")
    assert "return deadline not shown in Mail" in reply


@pytest.fixture
def edge_mailbox(mailbox, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX.with_name("hea458-mailbox.json")))
    return mailbox


def test_hea458_combined_shipping_and_return_status(edge_mailbox) -> None:
    reply = _chat("What is the status of order CEDAR-19?")
    assert "Cedar Market · order CEDAR-19 · delivered" in reply
    assert "refund pending" in reply
    assert "confirmed" not in reply
    assert "Cedar Market · order CEDAR-19 · refund pending" in _chat(
        "What is the return status for order CEDAR-19?"
    )
    assert not fixture_outbox_path(edge_mailbox).exists()


def test_hea458_order_status_phrasings_use_the_same_lookup(edge_mailbox) -> None:
    assert _chat("What is the order status for order CEDAR-19?") == _chat(
        "What is the status of order CEDAR-19?"
    )


@pytest.mark.parametrize("return_status", ["refund pending", "cancelled"])
def test_hea458_mixed_update_preserves_delivery(mailbox, monkeypatch, return_status) -> None:
    receipt = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", "Order confirmation #CEDAR-19", "2026-12-04",
    )
    delivered = replace(receipt, message_id="604", subject="Order #CEDAR-19 delivered", date="2026-12-05")
    update = replace(
        receipt, message_id="605", subject="Order #CEDAR-19 update", date="2026-12-10",
        body=f"Order status: processing\nShipping status: delivered\nReturn status: {return_status}",
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((receipt, delivered, update)))

    assert f"Cedar Market · order CEDAR-19 · delivered · {return_status} ·" in _chat(
        "What is the status of order CEDAR-19?"
    )
    assert f"Cedar Market · order CEDAR-19 · {return_status} ·" in _chat(
        "What is the return status for order CEDAR-19?"
    )


@pytest.mark.parametrize("prior_delivery, expected_status", [(True, "delivered"), (False, "processing")])
def test_hea458_refund_update_without_shipping_status(mailbox, monkeypatch, prior_delivery, expected_status) -> None:
    receipt = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", "Order confirmation #CEDAR-19", "2026-12-04",
    )
    delivered = replace(receipt, message_id="604", subject="Order #CEDAR-19 delivered", date="2026-12-05")
    update = replace(
        receipt, message_id="605", subject="Order #CEDAR-19 update", date="2026-12-10",
        body="Order status: processing\nReturn status: refund pending",
    )
    messages = (receipt, delivered, update) if prior_delivery else (receipt, update)
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend(messages))

    reply = _chat("What is the status of order CEDAR-19?")
    assert f"Cedar Market · order CEDAR-19 · {expected_status} · refund pending ·" in reply


@pytest.mark.parametrize("merchant_refund", [False, True])
def test_hea458_carrier_refund_status_does_not_merge(mailbox, monkeypatch, merchant_refund) -> None:
    receipt = runtime.MailMessageRow(
        "701", "Fern Supply <orders@fern.example>", "Order confirmation #FERN-237", "2026-12-04",
        body="Refund status: refund pending" if merchant_refund else "",
    )
    notice = runtime.MailMessageRow(
        "702", "UPS <updates@notify.ups.com>", "A package update", "2026-12-10",
        body="Order ID: FERN-237\nShipping status: in transit\n"
        "Tracking number: 1Z999AA10123456784\nRefund status: refund issued",
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((receipt, notice)))

    reply = _chat("Find order FERN-237")
    assert reply.count("FERN-237") == 1
    status = "in transit · refund pending" if merchant_refund else "in transit"
    assert f"Fern Supply · order FERN-237 · {status} · return deadline" in reply
    assert "refund issued" not in reply
    assert _UPS_LINK in reply


@pytest.mark.parametrize("merchant_deadline, expected_deadline", [
    ("Return by: January 4, 2027", "2027-01-04"),
    ("", "2027-01-05"),
])
def test_hea458_carrier_notice_preserves_merchant_return_details(
    mailbox, monkeypatch, merchant_deadline, expected_deadline,
) -> None:
    receipt = runtime.MailMessageRow(
        "701", "Fern Supply <orders@fern.example>", "Order confirmation #FERN-237", "2026-12-06",
        body=f"Order date: 2026-12-06\nReturn window: 30 days from purchase\n{merchant_deadline}",
    )
    notice = runtime.MailMessageRow(
        "702", "UPS <updates@notify.ups.com>", "A package update", "2026-12-10",
        body="Order ID: FERN-237\nShipping status: in transit\nTracking number: 1Z999AA10123456784\n"
        "Refund status: refund issued\nReturn by: December 20, 2026\n"
        "Return window: 10 days from purchase\nOrder date: 2026-12-10",
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((receipt, notice)))

    reply = _chat("Find order FERN-237")
    assert reply.count("FERN-237") == 1
    assert (
        "Fern Supply · order FERN-237 · in transit · return window 30 days from purchase · "
        f"return deadline {expected_deadline}"
    ) in reply
    assert _UPS_LINK in reply


def test_hea458_carrier_reads_share_the_budget(edge_mailbox, monkeypatch) -> None:
    read_ids = []
    read = runtime.read_mail_message

    def record_read(*, message_id):
        read_ids.append(message_id)
        return read(message_id=message_id)

    monkeypatch.setattr(runtime, "read_mail_message", record_read)

    reply = _chat("Find order FERN-458")
    assert reply.count("FERN-458") == 1
    assert "Fern Supply · order FERN-458 · in transit" in reply
    assert _UPS_LINK in reply
    assert len(read_ids) == len(set(read_ids)) <= 103  # 100 carrier reads plus three subject matches
    assert not fixture_outbox_path(edge_mailbox).exists()


@pytest.mark.parametrize("prior_delivery", [False, True])
def test_hea458_refund_update_preserves_latest_shipment(mailbox, monkeypatch, prior_delivery) -> None:
    receipt = runtime.MailMessageRow(
        "603", "Cedar Market <help@cedar.example>", "Order confirmation #CEDAR-19", "2026-12-04",
    )
    shipped = replace(
        receipt, message_id="604", subject="Order #CEDAR-19 shipped", date="2026-12-06T07:00:00Z",
    )
    returned = replace(
        receipt, message_id="605", subject="Order #CEDAR-19 update", date="2026-12-10",
        body="Order status: processing\nRefund status: refund pending",
    )
    messages = (receipt, shipped, returned)
    if prior_delivery:
        messages += (replace(
            receipt, message_id="606", subject="Order #CEDAR-19 delivered", date="2026-12-06T08:00:00+02:00",
            body="Delivery date: 2026-12-05",
        ),)
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend(messages))

    assert "Cedar Market · order CEDAR-19 · shipped · refund pending ·" in _chat("Find order CEDAR-19")


@pytest.mark.parametrize("with_delivery", [False, True])
def test_hea458_delivery_window_requires_delivered_event(mailbox, monkeypatch, with_delivery) -> None:
    receipt = runtime.MailMessageRow(
        "701", "Fern Supply <orders@fern.example>", "Order confirmation #FERN-237", "2026-12-04",
        body="Return window: 30 days from delivery",
    )
    notice = runtime.MailMessageRow(
        "702", "UPS <updates@notify.ups.com>", "Package notification", "2026-12-10",
        body="Order ID: FERN-237\nShipping status: in transit\nDelivered on: 2026-12-12",
    )
    delivered = replace(
        notice, message_id="703", date="2026-12-05",
        body="Order ID: FERN-237\nShipping status: delivered\nDelivery date: 2026-12-05",
    )
    messages = (receipt, notice, delivered) if with_delivery else (receipt, notice)
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend(messages))

    deadline = "2027-01-04" if with_delivery else "not shown in Mail"
    assert f"return window 30 days from delivery · return deadline {deadline}" in _chat("Find order FERN-237")


def test_hea458_carrier_bucket_reads_newest_notice_before_older_bulletins(mailbox, monkeypatch) -> None:
    receipt = runtime.MailMessageRow(
        "701", "Fern Supply <orders@fern.example>", "Order confirmation #FERN-237", "2026-12-04",
    )
    notice = runtime.MailMessageRow(
        "702", "UPS <updates@notify.ups.com>", "Package notification", "2026-12-06T07:00:00Z",
        body="Order ID: FERN-237\nShipping status: in transit\nTracking number: 1Z999AA10123456784",
    )
    bulletins = tuple(
        runtime.MailMessageRow(
            f"bulletin-{domain}-{index}", f"updates@{domain}", "Service bulletin", "2026-12-06T08:00:00+02:00",
        )
        for domain in ("ups.com", "fedex.com")
        for index in range(50)
    )
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeMailBackend((*bulletins, receipt, notice)))

    reply = _chat("Find order FERN-237")
    assert "Fern Supply · order FERN-237 · in transit" in reply
    assert _UPS_LINK in reply
