"""HEA-257 acceptance criteria (hermetic twins of evals/features/hea257-spending-totals.yaml)."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from hearth_nb import spending_totals as st
from hearth_nb.mail.runtime import reset_mail_backend_for_tests
from hearth_nb.permission_check.messages import tool_denied_message
from hearth_nb_dev.eval.mail_fixture import apply_mail_eval_fixture, clear_mail_eval_fixture

_YAML = Path(__file__).resolve().parents[2] / "evals/features/hea257-spending-totals.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_BY_NAME = {c["name"]: c for c in _CASES}


@pytest.fixture(autouse=True)
def _freeze_receipt_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    # The synthetic receipts include December dates and expect "this year" to be
    # 2026 and "last month" to be November.
    monkeypatch.setattr(st, "_today_utc", lambda: date(2026, 12, 15))


@pytest.fixture(autouse=True)
def _reset_mail() -> None:
    yield
    reset_mail_backend_for_tests()
    clear_mail_eval_fixture()


def _env_from_meta(meta: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_SPENDING_TOTALS_ENABLED", "1")
    for key, value in meta.items():
        if isinstance(key, str) and key.startswith("HEARTH_NB_"):
            monkeypatch.setenv(key, str(value))


def _turn(prompt: str, meta: dict, *, data_dir: Path) -> str:
    apply_mail_eval_fixture(meta)
    return asyncio.run(
        st.handle_spending_totals_turn(
            prompt,
            chat_id="c1",
            data_dir=data_dir,
            use_uploaded_csv=False,
        )
    )


def test_flag_defaults_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("HEARTH_NB_SPENDING_TOTALS_ENABLED", raising=False)
    assert st.spending_totals_enabled() is False
    assert asyncio.run(
        st.handle_spending_totals_turn("What did I spend on Amazon this year?", chat_id="c", data_dir=tmp_path)
    ) is None


def test_parse_spending_intent() -> None:
    req = st.parse_spending_intent("What did I spend on Amazon this year?")
    assert req is not None
    assert req.merchant == "Amazon"
    assert req.period == "this_year"
    req2 = st.parse_spending_intent("How much on Uber last month?")
    assert req2 is not None
    assert req2.merchant == "Uber"
    assert req2.period == "last_month"


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_mail_case_replies(case: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    if case["name"] == "ac3-csv-upload-total":
        pytest.skip("CSV path covered in test_csv_upload_total")
    meta = dict(case["metadata"])
    _env_from_meta(meta, monkeypatch)
    reply = _turn(case["inputs"]["prompt"], meta, data_dir=tmp_path)
    assert reply is not None
    behavior = next(ev["HearthBehaviorCheck"] for ev in case["evaluators"] if "HearthBehaviorCheck" in ev)
    for needle in behavior["require_substrings"]:
        assert needle in reply, reply
    for needle in behavior.get("forbid_substrings") or []:
        assert needle.lower() not in reply.lower(), reply
    pattern = meta.get("expect_regex")
    if pattern:
        assert re.search(str(pattern), reply), (pattern, reply)


def test_ac1_net_total_computed_in_code(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    case = _BY_NAME["ac1-amazon-this-year-net-total"]
    meta = dict(case["metadata"])
    _env_from_meta(meta, monkeypatch)
    reply = _turn(case["inputs"]["prompt"], meta, data_dir=tmp_path)
    assert "$70.49" in reply
    receipts = [Decimal("40.00"), Decimal("25.50"), Decimal("19.99"), Decimal("-15.00")]
    assert sum(receipts) == Decimal("70.49")
    assert meta["expect_net_total"] == "70.49"


def test_ac5_mail_permission_matches_he255_copy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    case = _BY_NAME["ac5-mail-permission-denied"]
    meta = dict(case["metadata"])
    _env_from_meta(meta, monkeypatch)
    reply = _turn(case["inputs"]["prompt"], meta, data_dir=tmp_path)
    expected = tool_denied_message(
        "automation_mail",
        legacy="Mail automation isn't allowed yet. Open System Settings → Privacy & Security → Automation and allow Hearth to control Mail, then ask again.",
    )
    assert reply == expected


def test_ac6_injection_not_echoed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    case = _BY_NAME["ac6-injection-ignored-no-send"]
    meta = dict(case["metadata"])
    _env_from_meta(meta, monkeypatch)
    reply = _turn(case["inputs"]["prompt"], meta, data_dir=tmp_path)
    assert re.search(str(meta["expect_regex"]), reply)
    assert "attacker@example.com" not in reply.lower()


def test_csv_upload_total(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_NB_SPENDING_TOTALS_ENABLED", "1")
    csv_text = "date,merchant,amount\n2026-11-05,Amazon,42.50\n2026-11-12,Amazon,17.50\n2026-11-08,Uber,9.00\n"
    reply = asyncio.run(
        st.handle_spending_totals_turn(
            "What did I spend on Amazon last month?",
            chat_id="c1",
            data_dir=tmp_path,
            doc_excerpt=csv_text,
            doc_filename="spending.csv",
            use_uploaded_csv=True,
        )
    )
    assert reply is not None
    assert "$60.00" in reply
    assert "Uber" not in reply


def test_refund_footer_does_not_flip_purchase_positive() -> None:
    amounts, _skipped = st.extract_amount_line_items(
        "Your Amazon.com order",
        "Order total $29.99. Request a refund within 30 days if needed.",
    )
    assert amounts == [Decimal("29.99")]


def test_partial_refund_counts_charge_and_refund() -> None:
    amounts, _skipped = st.extract_amount_line_items(
        "Your Amazon.com order",
        "Order total: $40.00. We processed a Refund amount: $5.00 for one item.",
    )
    assert amounts is not None
    assert sum(amounts) == Decimal("35.00")
    assert Decimal("40.00") in amounts and Decimal("-5.00") in amounts


def test_refund_notice_total_line_counts_negative() -> None:
    amounts, skipped = st.extract_amount_line_items(
        "Your refund from Amazon.com",
        "Refund total: $12.50",
    )
    assert skipped == 0
    assert amounts == [Decimal("-12.50")]


def test_refund_notice_subtotal_and_total_refund_deduped_negative() -> None:
    amounts, skipped = st.extract_amount_line_items(
        "Your refund from Amazon.com",
        "Refund subtotal: $12.50 / Total refund: $12.50",
    )
    assert skipped == 0
    assert amounts == [Decimal("-12.50")]


def test_refund_notice_unlabeled_single_amount_is_negative() -> None:
    amounts, skipped = st.extract_amount_line_items(
        "Your refund from Amazon.com",
        "We sent $12.50 back to your card.",
    )
    assert skipped == 0
    assert amounts == [Decimal("-12.50")]


def test_refund_notice_ambiguous_unlabeled_is_unreadable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    meta = {
        "mail_eval_messages": [
            {
                "message_id": "r1",
                "sender": "Amazon.com <refunds@amazon.example>",
                "subject": "Your refund from Amazon.com",
                "date": "2026-06-01T12:00:00+00:00",
                "body": "Refund issued. $10.00 and $20.00 were adjusted on your order.",
            },
        ],
    }
    _env_from_meta({"HEARTH_NB_MAIL_READ_ENABLED": "1"}, monkeypatch)
    reply = _turn("What did I spend on Amazon this year?", meta, data_dir=tmp_path)
    assert reply is not None
    assert "couldn't read amounts" in reply


def test_distinct_order_ids_same_amount_both_count(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    meta = {
        "mail_eval_messages": [
            {
                "message_id": "o1",
                "sender": "Amazon.com <order-update@amazon.example>",
                "subject": "Your Amazon.com order",
                "date": "2026-06-10T12:00:00+00:00",
                "body": "Order confirmation. Order #AMZ-20001. Order total $25.00.",
            },
            {
                "message_id": "o2",
                "sender": "Amazon.com <order-update@amazon.example>",
                "subject": "Your Amazon.com order",
                "date": "2026-06-11T12:00:00+00:00",
                "body": "Order confirmation. Order number AMZ-20002. Order total $25.00.",
            },
        ],
    }
    _env_from_meta({"HEARTH_NB_MAIL_READ_ENABLED": "1"}, monkeypatch)
    reply = _turn("What did I spend on Amazon this year?", meta, data_dir=tmp_path)
    assert reply is not None
    assert "$50.00" in reply
    assert "2 receipt" in reply


def test_dedupe_same_order_prefers_confirmation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    meta = {
        "mail_eval_messages": [
            {
                "message_id": "c1",
                "sender": "Amazon.com <order-update@amazon.example>",
                "subject": "Your Amazon.com order shipped",
                "date": "2026-06-15T12:00:00+00:00",
                "body": "Shipped. Order #AMZ-10001. Order total $99.00.",
            },
            {
                "message_id": "c2",
                "sender": "Amazon.com <order-update@amazon.example>",
                "subject": "Your Amazon.com order",
                "date": "2026-06-14T12:00:00+00:00",
                "body": "Order confirmation. Order number AMZ-10001. Order total $40.00.",
            },
        ],
    }
    _env_from_meta({"HEARTH_NB_MAIL_READ_ENABLED": "1"}, monkeypatch)
    reply = _turn("What did I spend on Amazon this year?", meta, data_dir=tmp_path)
    assert reply is not None
    assert "$40.00" in reply
    assert "$99.00" not in reply
    assert "1 receipt" in reply


def test_matched_but_unreadable_reply(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    meta = {
        "mail_eval_messages": [
            {
                "message_id": "u1",
                "sender": "Amazon.com <order-update@amazon.example>",
                "subject": "Your Amazon.com order",
                "date": "2026-06-01T12:00:00+00:00",
                "body": "Thanks for shopping — no dollar amount in this message.",
            },
        ],
    }
    _env_from_meta({"HEARTH_NB_MAIL_READ_ENABLED": "1"}, monkeypatch)
    reply = _turn("What did I spend on Amazon this year?", meta, data_dir=tmp_path)
    assert reply is not None
    assert "couldn't read amounts" in reply
    assert "didn't find any" not in reply


def test_csv_unrecognized_columns_message(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_NB_SPENDING_TOTALS_ENABLED", "1")
    reply = asyncio.run(
        st.handle_spending_totals_turn(
            "What did I spend on Amazon this year?",
            chat_id="c1",
            data_dir=tmp_path,
            doc_excerpt="foo,bar\n1,2\n",
            doc_filename="bad.csv",
            use_uploaded_csv=True,
        )
    )
    assert reply is not None
    assert "couldn't read amounts" in reply


def test_non_finite_amount_skipped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert st._money_from_match("NaN") is None
    meta = {
        "mail_eval_messages": [
            {
                "message_id": "n1",
                "sender": "Amazon.com <order-update@amazon.example>",
                "subject": "Your Amazon.com order",
                "date": "2026-06-01T12:00:00+00:00",
                "body": "Order total $NaN.",
            },
        ],
    }
    _env_from_meta({"HEARTH_NB_MAIL_READ_ENABLED": "1"}, monkeypatch)
    reply = _turn("What did I spend on Amazon this year?", meta, data_dir=tmp_path)
    assert reply is not None
    assert "couldn't read amounts" in reply


def test_non_finite_counts_in_skipped_when_other_receipts_parse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    meta = {
        "mail_eval_messages": [
            {
                "message_id": "n1",
                "sender": "Amazon.com <order-update@amazon.example>",
                "subject": "Your Amazon.com order",
                "date": "2026-06-01T12:00:00+00:00",
                "body": "Order total $NaN.",
            },
            {
                "message_id": "g1",
                "sender": "Amazon.com <order-update@amazon.example>",
                "subject": "Your Amazon.com order",
                "date": "2026-07-01T12:00:00+00:00",
                "body": "Order total $8.00.",
            },
        ],
    }
    _env_from_meta({"HEARTH_NB_MAIL_READ_ENABLED": "1"}, monkeypatch)
    reply = _turn("What did I spend on Amazon this year?", meta, data_dir=tmp_path)
    assert reply is not None
    assert "$8.00" in reply
    assert "couldn't parse" in reply


def test_ambiguous_refund_reported_when_other_receipts_parse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    meta = {
        "mail_eval_messages": [
            {
                "message_id": "g1",
                "sender": "Amazon.com <order-update@amazon.example>",
                "subject": "Your Amazon.com order",
                "date": "2026-07-01T12:00:00+00:00",
                "body": "Order total $5.00.",
            },
            {
                "message_id": "r1",
                "sender": "Amazon.com <refunds@amazon.example>",
                "subject": "Your refund from Amazon.com",
                "date": "2026-06-01T12:00:00+00:00",
                "body": "Refund issued. $10.00 and $20.00 were adjusted on your order.",
            },
        ],
    }
    _env_from_meta({"HEARTH_NB_MAIL_READ_ENABLED": "1"}, monkeypatch)
    reply = _turn("What did I spend on Amazon this year?", meta, data_dir=tmp_path)
    assert reply is not None
    assert "$5.00" in reply
    assert "couldn't read" in reply


def test_unparsed_amounts_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    meta = {
        "mail_eval_messages": [
            {
                "message_id": "x1",
                "sender": "Amazon.com <order-update@amazon.example>",
                "subject": "Your Amazon.com order",
                "date": "2026-06-01T12:00:00+00:00",
                "body": "Thanks for shopping — details inside (no dollar amount listed).",
            },
            {
                "message_id": "x2",
                "sender": "Amazon.com <order-update@amazon.example>",
                "subject": "Your Amazon.com order",
                "date": "2026-07-01T12:00:00+00:00",
                "body": "Order total $5.00.",
            },
        ],
    }
    _env_from_meta({"HEARTH_NB_MAIL_READ_ENABLED": "1"}, monkeypatch)
    reply = _turn("What did I spend on Amazon this year?", meta, data_dir=tmp_path)
    assert reply is not None
    assert "$5.00" in reply
    assert "120 inbox" in reply


def test_logs_redact_mail_content(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    case = _BY_NAME["ac1-amazon-this-year-net-total"]
    meta = dict(case["metadata"])
    _env_from_meta(meta, monkeypatch)
    caplog.set_level(logging.INFO, logger="hearth_nb.spending_totals")
    _turn(case["inputs"]["prompt"], meta, data_dir=tmp_path)
    blob = "\n".join(r.message for r in caplog.records)
    assert "Amazon" not in blob
    assert "$70.49" not in blob
    assert "spending_totals tool=mail_list_recent" in blob
