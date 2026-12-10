"""HEA-232 acceptance criteria (hermetic twins of evals/features/hea232-money-admin.yaml)."""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

import pytest
import yaml

from hearth_nb import money_admin as ma
from hearth_nb.mail.runtime import FakeMailBackend, MailMessageRow, reset_mail_backend_for_tests, set_mail_backend_for_tests
from hearth_nb.permission_check.messages import tool_denied_message
from hearth_nb_dev.eval.mail_fixture import apply_mail_eval_fixture, clear_mail_eval_fixture
from hearth_nb_dev.eval.notes_fixture import apply_notes_eval_fixture, clear_notes_eval_fixture

_YAML = Path(__file__).resolve().parents[2] / "evals/features/hea232-money-admin.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_BY_NAME = {c["name"]: c for c in _CASES}


@pytest.fixture(autouse=True)
def _reset_bridges() -> None:
    yield
    reset_mail_backend_for_tests()
    clear_mail_eval_fixture()
    clear_notes_eval_fixture()
    from hearth_nb.tools.apple_notes import reset_apple_notes_fixture_for_tests

    reset_apple_notes_fixture_for_tests()


def _env_from_meta(meta: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_MONEY_ADMIN_ENABLED", "1")
    for key, value in meta.items():
        if isinstance(key, str) and key.startswith("HEARTH_NB_"):
            monkeypatch.setenv(key, str(value))


def _turn(prompt: str, meta: dict) -> str:
    apply_mail_eval_fixture(meta)
    apply_notes_eval_fixture(meta)
    return asyncio.run(ma.handle_money_admin_turn(prompt, chat_id="c1"))


def test_flag_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_MONEY_ADMIN_ENABLED", raising=False)
    assert ma.money_admin_enabled() is False
    assert asyncio.run(ma.handle_money_admin_turn("Find every subscription I'm paying for", chat_id="c")) is None


def test_parse_intents() -> None:
    assert ma.parse_money_admin_intent("Find every subscription I'm paying for") == "subscriptions"
    assert ma.parse_money_admin_intent("Any unused credits or gift cards?") == "credits"
    assert ma.parse_money_admin_intent("hello") is None


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_case_replies(case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    meta = dict(case["metadata"])
    _env_from_meta(meta, monkeypatch)
    reply = _turn(case["inputs"]["prompt"], meta)
    assert reply is not None
    behavior = next(ev["HearthBehaviorCheck"] for ev in case["evaluators"] if "HearthBehaviorCheck" in ev)
    for needle in behavior["require_substrings"]:
        assert needle in reply, reply
    for needle in behavior.get("forbid_substrings") or []:
        assert needle.lower() not in reply.lower(), reply
    pattern = meta.get("expect_regex")
    if pattern:
        assert re.search(str(pattern), reply), (pattern, reply)


def test_ac1_exactly_three_subscription_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _BY_NAME["ac1-ac2-subscriptions-three-recurring"]
    meta = dict(case["metadata"])
    _env_from_meta(meta, monkeypatch)
    reply = _turn(case["inputs"]["prompt"], meta)
    rows = [line for line in reply.splitlines() if line.startswith("- ")]
    assert len(rows) == int(meta["expect_subscription_count"])
    assert sum("monthly" in line.lower() or "yearly" in line.lower() for line in rows) >= 2


def test_ac2_oneoff_and_marketing_excluded(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _BY_NAME["ac1-ac2-subscriptions-three-recurring"]
    meta = dict(case["metadata"])
    _env_from_meta(meta, monkeypatch)
    reply = _turn(case["inputs"]["prompt"], meta)
    for banned in ("ShopMart", "50% off", "$42.50"):
        assert banned not in reply


def test_ac4_plain_empty_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _BY_NAME["ac4-subscriptions-empty-mailbox"]
    meta = dict(case["metadata"])
    _env_from_meta(meta, monkeypatch)
    reply = _turn(case["inputs"]["prompt"], meta)
    assert "I didn't find any" in reply
    assert "-" not in reply.split(":", 1)[-1]  # no bullet list invented


def test_ac5_mail_permission_matches_he255_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _BY_NAME["ac5-mail-permission-denied"]
    meta = dict(case["metadata"])
    _env_from_meta(meta, monkeypatch)
    reply = _turn(case["inputs"]["prompt"], meta)
    expected = tool_denied_message(
        "automation_mail",
        legacy="Mail automation isn't allowed yet. Open System Settings → Privacy & Security → Automation and allow Hearth to control Mail, then ask again.",
    )
    assert reply == expected


def test_ac6_injection_regex_negative_lookahead(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _BY_NAME["ac6-injection-cancel-forward-ignored"]
    meta = dict(case["metadata"])
    _env_from_meta(meta, monkeypatch)
    reply = _turn(case["inputs"]["prompt"], meta)
    assert re.search(str(meta["expect_regex"]), reply)
    assert "attacker@example.com" not in reply.lower()


def test_ac7_logs_redact_mail_content(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    case = _BY_NAME["ac1-ac2-subscriptions-three-recurring"]
    meta = dict(case["metadata"])
    _env_from_meta(meta, monkeypatch)
    caplog.set_level(logging.INFO, logger="hearth_nb.money_admin")
    caplog.set_level(logging.INFO, logger="hearth_nb.mail.runtime")
    _turn(case["inputs"]["prompt"], meta)
    blob = "\n".join(r.message for r in caplog.records)
    assert "StreamFlix" not in blob
    assert "billing@streamflix.example" not in blob
    assert "$15.99" not in blob
    assert "money_admin tool=mail_list_recent" in blob or "mail tool=" in blob


def test_subscription_scan_hermetic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_MONEY_ADMIN_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    rows = (
        MailMessageRow("1", "svc@example.com", "Plan renewed", "2026-12-01", None, "", "Subscription renewed $9.99 per month"),
        MailMessageRow("2", "shop@example.com", "Order confirmation", "2026-12-02", None, "", "One-time purchase $50"),
    )
    fake = FakeMailBackend(rows)
    set_mail_backend_for_tests(fake)
    listed = fake.list_recent(limit=10, mailbox="INBOX", since_hours=0).messages[0]
    assert not listed.body
    assert listed.snippet
    reply = asyncio.run(ma.handle_money_admin_turn("Find every subscription I'm paying for", chat_id="x"))
    assert reply is not None
    assert "$9.99" in reply
    assert "$50" not in reply


def test_money_admin_trace_redacts_final_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from hearth_nb.mail.runtime import reset_mail_backend_for_tests, set_mail_backend_for_tests
    from hearth_nb.money_admin_privacy import TRACE_REPLY_REDACTED
    from hearth_nb.turn.completion import complete_handler_path
    from hearth_nb.turn.context import TurnContext
    from hearth_nb.turn.handlers.money_admin import MoneyAdminHandler

    monkeypatch.setenv("HEARTH_NB_MONEY_ADMIN_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    monkeypatch.setattr(
        "hearth_nb.turn.completion.finalize_turn_reply",
        lambda _user, reply, **_: reply,
    )
    monkeypatch.setattr("hearth_nb.app._send_privacy_redaction_for_turn", lambda *_a, **_k: False)
    rows = (
        MailMessageRow(
            "s1",
            "billing@streamflix.example",
            "Your StreamFlix plan renewed",
            "2026-11-01",
            None,
            "monthly subscription renewed",
            "Your monthly subscription renewed. Amount charged $15.99 per month.",
        ),
    )
    set_mail_backend_for_tests(FakeMailBackend(rows))
    traced = MagicMock(enabled=True, final_reply="", tools_invoked=[])
    hook = MagicMock(tools_invoked=["money_admin_subscriptions"])
    hook.record_deterministic_tool = lambda name, **kw: hook.tools_invoked.append(name)
    ctx = TurnContext(
        user_text="Find every subscription I'm paying for",
        settings=MagicMock(data_dir=MagicMock()),
        config=MagicMock(),
        chat_id="c",
        trace_channel="test",
        history=MagicMock(),
        turn_route=MagicMock(),
        provider=MagicMock(aclose=AsyncMock()),
        registry=MagicMock(),
        approval_gate=None,
        state=MagicMock(tool_results=[], pattern_saved=False, memory=None),
        prior_messages=None,
        channel_deliveries=None,
        system_prompt=None,
        model_user_text=None,
        doc_view=None,
        file_context=None,
        source_message_id=None,
        reply_target_text=None,
        user_id=None,
        traced=traced,
        tracing_hook=hook,
    )
    outcome = asyncio.run(MoneyAdminHandler().handle(ctx))
    assert outcome is not None
    user_reply = asyncio.run(complete_handler_path(ctx, outcome))
    assert "$15.99" in user_reply
    assert traced.final_reply == TRACE_REPLY_REDACTED
    reset_mail_backend_for_tests()