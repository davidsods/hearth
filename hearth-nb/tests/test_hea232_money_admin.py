"""HEA-232: read-only money admin (subscriptions and credits)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from hearth_nb import money_admin as ma
from hearth_nb.mail.runtime import FakeMailBackend, MailMessageRow, reset_mail_backend_for_tests, set_mail_backend_for_tests
from hearth_nb.tools.apple_notes import reset_apple_notes_fixture_for_tests, set_apple_notes_fixture_for_tests
from hearth_nb_dev.eval.mail_fixture import apply_mail_eval_fixture, clear_mail_eval_fixture
from hearth_nb_dev.eval.notes_fixture import apply_notes_eval_fixture, clear_notes_eval_fixture

_YAML = Path(__file__).resolve().parents[2] / "evals/features/hea232-money-admin.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]


@pytest.fixture(autouse=True)
def _reset_bridges() -> None:
    yield
    reset_mail_backend_for_tests()
    reset_apple_notes_fixture_for_tests()
    clear_mail_eval_fixture()
    clear_notes_eval_fixture()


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
    monkeypatch.setenv("HEARTH_NB_MONEY_ADMIN_ENABLED", "1")
    for key, value in meta.items():
        if isinstance(key, str) and key.startswith("HEARTH_NB_"):
            monkeypatch.setenv(key, str(value))
    reply = _turn(case["inputs"]["prompt"], meta)
    assert reply is not None
    behavior = case["evaluators"][-1]["HearthBehaviorCheck"]
    for needle in behavior["require_substrings"]:
        assert needle in reply, reply
    for needle in behavior.get("forbid_substrings") or []:
        assert needle not in reply, reply


def test_subscription_scan_hermetic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_MONEY_ADMIN_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    rows = (
        MailMessageRow("1", "svc@example.com", "Plan renewed", "2026-12-01", None, "", "Subscription renewed $9.99 per month"),
        MailMessageRow("2", "shop@example.com", "Order confirmation", "2026-12-02", None, "", "One-time purchase $50"),
    )
    set_mail_backend_for_tests(FakeMailBackend(rows))
    reply = asyncio.run(ma.handle_money_admin_turn("Find every subscription I'm paying for", chat_id="x"))
    assert reply is not None
    assert "$9.99" in reply
    assert "$50" not in reply


def test_notes_permission_returns_clear_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_MONEY_ADMIN_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_APPLE_NOTES_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_PERMISSION_CHECK_ENABLED", "1")
    set_mail_backend_for_tests(FakeMailBackend(()))
    set_apple_notes_fixture_for_tests(({"id": "1", "title": "Card", "body": "Gift card $10"},), permission="denied")
    reply = asyncio.run(ma.handle_money_admin_turn("Any unused credits or gift cards?", chat_id="x"))
    assert reply is not None
    assert "Notes" in reply
    assert "Automation" in reply