"""Scheduled page checks use the real approval gate and watch tick, without network."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hearth_nb import approvals_store
from hearth_nb.app import chat, load_settings
from hearth_nb.approvals_store import ApprovalsStore
from hearth_nb.channels.telegram_approvals import _GATES, approval_gate_for
from hearth_nb.scheduled_tasks.access import open_store
from hearth_nb.reply_prompt_guard import SAFE_SYSTEM_PROMPT_LEAK_REPLY
from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
from hearth_nb.store.db import drop_hearth_db_handle, get_hearth_db
from hearth_nb.watch import service as watch

CHAT, USER = "fixture-chat", "fixture-user"
URL = "https://shop.example/lamp"
PROMPT = f"Check {URL} every evening and tell me if the price drops below $200."
FIXTURE = Path(__file__).with_name("fixtures") / "hea414_shop.html"


def at(day: int, hour: int) -> float:
    return datetime(2026, 11, day, hour, tzinfo=ZoneInfo("America/New_York")).timestamp()


@pytest.fixture
def env(tmp_path, monkeypatch):
    for key, value in {
        "HEARTH_DATA_DIR": str(tmp_path),
        "HEARTH_USER_TIMEZONE": "America/New_York",
        "HEARTH_NB_PERSISTED_APPROVALS_ENABLED": "1",
        "HEARTH_NB_SCHEDULED_TASKS_ENABLED": "1",
        "HEARTH_NB_SCHEDULED_PAGE_WATCH_ENABLED": "1",
        "HEARTH_NB_WATCH_PAGE_ENABLED": "1",
        "HEARTH_WEB_RESEARCH_ENABLED": "true",
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)

    async def unexpected(*args, **kwargs):
        pytest.fail("Scheduled page-watch setup must not use the network or model")

    monkeypatch.setattr("hearth_nb.app.resolve_turn_route", unexpected)
    monkeypatch.setattr("hearth_nb.app.HearthOllamaProvider.chat", unexpected)
    monkeypatch.setattr(watch, "fetch_page_html", unexpected)
    settings = load_settings()
    yield settings
    asyncio.run(watch.stop_watch_cron())
    _GATES.pop(str(settings.data_dir.resolve()), None)
    drop_hearth_db_handle(tmp_path / "nb" / "hearth.db")


@pytest.mark.parametrize(
    ("request_text", "wake_at", "next_evening"),
    [
        (PROMPT, at(1, 18), at(2, 18)),
        (f"Watch {URL} daily at 6pm for a price below 200", at(3, 9), at(3, 18)),
    ],
    ids=["on-time", "after-sleep"],
)
def test_yes_creates_one_watch_and_delivers_once_on_time_or_after_sleep(
    env, monkeypatch, request_text, wake_at, next_evening,
):
    fetched, sent = [], []
    now, price = at(1, 16), 225
    html = FIXTURE.read_text(encoding="utf-8")

    async def fetch(url):
        assert url == URL
        fetched.append((now, url))
        return html.replace("PRICE", str(price))

    async def deliver(chat_id, reply):
        sent.append((chat_id, reply))

    async def say(text, sender=USER):
        return await chat(text, settings=env, chat_id=CHAT, user_id=sender, trace_channel="telegram")

    service = watch.WatchService(env.data_dir, fetch=fetch, deliver=deliver, clock=lambda: now)
    monkeypatch.setattr(watch, "_ACTIVE", service)

    async def run():
        nonlocal now, price
        gate = approval_gate_for(env)
        prompt = await say(request_text)
        assert "Reply **yes**" in prompt
        assert "Every day at 6:00 PM (America/New_York)" in prompt and "below 200" in prompt
        assert URL in prompt
        assert "I'll notify you in this chat when that condition becomes true." in prompt
        assert service.list_for_chat(CHAT) == [] and fetched == []
        pending = gate.get_pending(CHAT)
        assert pending.action_type == "schedule_page_watch"
        await say("yes")  # The confirm has not been marked delivered.
        assert service.list_for_chat(CHAT) == [] and fetched == []
        mark_confirm_delivered_after_send(gate, CHAT, pending.action_id, user_id=USER, sent_text=prompt)
        await say("yes", sender="other-user")
        assert service.list_for_chat(CHAT) == [] and fetched == []
        assert "Cancelled" in await say("no")
        assert service.list_for_chat(CHAT) == [] and fetched == []

        prompt = await say(request_text)
        pending = gate.get_pending(CHAT)
        mark_confirm_delivered_after_send(gate, CHAT, pending.action_id, user_id=USER, sent_text=prompt)
        _GATES.pop(str(env.data_dir.resolve()))  # A replacement gate must execute the persisted yes.
        assert "Watching (#1)" in await say("yes")
        (watch_row,) = service.list_for_chat(CHAT)
        assert watch_row["next_check"] == at(1, 18) and fetched == [(at(1, 16), URL)]
        assert watch_row["value"] == "200"
        assert open_store(env.data_dir).list_for_chat(CHAT) == []

        assert "Reply **yes**" in await say(f"Every day at 6pm, tell me if the price at {URL} falls below $200.00")
        gate = approval_gate_for(env)
        gate.mark_confirm_shown(CHAT)
        assert "Already watching that (#1)" in await say("yes")
        assert len(fetched) == 1
        (reused,) = service.list_for_chat(CHAT)
        assert dict(reused) == dict(watch_row)
        assert "Every day at 6:00 PM" in await say("list watches")
        ordinary = await say(f"Watch {URL} for a price below $200 every 30 minutes")
        assert "Already watching that (#1)" in ordinary and "every day at 6:00 PM" in ordinary
        assert [dict(row) for row in service.list_for_chat(CHAT)] == [dict(watch_row)]

        now, price = at(1, 18) - 1, 195
        await service.check_due()
        assert len(fetched) == 1 and sent == []
        # Skip two evening slots in the sleep case, then reload the saved watch.
        now, price = wake_at, 220
        resumed = watch.WatchService(env.data_dir, fetch=fetch, deliver=deliver, clock=lambda: now)
        await resumed.check_due()
        await resumed.check_due()
        assert fetched == [(at(1, 16), URL), (now, URL)]
        assert sent == []
        (saved,) = resumed.list_for_chat(CHAT)
        assert saved["next_check"] == next_evening and saved["met"] == 0
        now, price = next_evening, 195
        await resumed.check_due()
        assert fetched[-1] == (now, URL) and len(fetched) == 3
        ((recipient, alert),) = sent
        assert recipient == CHAT and "Current value: 195" in alert
        local_evening = datetime.fromtimestamp(next_evening, ZoneInfo("America/New_York"))
        now, price = (local_evening + timedelta(days=1)).timestamp(), 180
        (saved,) = resumed.list_for_chat(CHAT)
        assert saved["next_check"] == now and saved["met"] == 1
        await resumed.check_due()
        assert fetched[-1] == (now, URL) and len(fetched) == 4
        assert sent == [(recipient, alert)]

    asyncio.run(run())


@pytest.mark.parametrize("older_row", [False, True])
def test_yes_after_five_minutes_does_not_create_a_watch(env, monkeypatch, older_row):
    now = datetime(2026, 11, 1, 16, tzinfo=UTC)
    monkeypatch.setattr(approvals_store, "_utc_now", lambda: now)
    monkeypatch.setenv("HEARTH_NB_APPROVAL_TTL_SECONDS", "3600")
    service = watch.WatchService(env.data_dir)
    monkeypatch.setattr(watch, "_ACTIVE", service)

    async def say(text):
        return await chat(text, settings=env, chat_id=CHAT, user_id=USER, trace_channel="telegram")

    async def run():
        nonlocal now
        assert "Reply **yes**" in await say(PROMPT)
        gate = approval_gate_for(env)
        gate.mark_confirm_shown(CHAT)
        row = gate._approval_row_by_id(gate.get_pending(CHAT).action_id)
        assert datetime.fromisoformat(row.expires_at) == now + timedelta(seconds=300)
        if older_row:
            db = get_hearth_db(env.data_dir)
            with db.lock, db.conn:
                db.conn.execute(
                    "UPDATE approvals SET expires_at=? WHERE id=?",
                    ((now + timedelta(hours=1)).isoformat(), row.id),
                )

        now += timedelta(seconds=301)
        assert "expired" in await say("yes")
        assert gate.get_pending(CHAT) is None
        assert service.list_for_chat(CHAT) == []

    asyncio.run(run())


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("Check this page every evening and tell me if the price drops below $200.", "Send me one page link"),
        (f"Every day at 5, check {URL} for changes.", "5 AM or 5 PM"),
        (f"Check {URL}?signature=fixture-secret every evening for changes.", "Remove the credential"),
        (f"Every evening check {URL} and tell me if a good deal shows up.", "couldn't read that page condition"),
    ],
)
def test_missing_ambiguous_or_credential_inputs_save_nothing(env, prompt, expected):
    reply = asyncio.run(chat(prompt, settings=env, chat_id=CHAT, user_id=USER))
    assert expected in reply and "fixture-secret" not in reply
    assert approval_gate_for(env).get_pending(CHAT) is None
    assert open_store(env.data_dir).list_for_chat(CHAT) == []


def test_existing_interval_watch_is_rescheduled_only_after_yes(env, monkeypatch):
    fetched = []

    async def fetch(url):
        fetched.append(url)
        return FIXTURE.read_text(encoding="utf-8").replace("PRICE", "225")

    service = watch.WatchService(env.data_dir, fetch=fetch, clock=lambda: at(1, 16))
    monkeypatch.setattr(watch, "_ACTIVE", service)

    async def run():
        async def say(text):
            return await chat(text, settings=env, chat_id=CHAT, user_id=USER)

        assert "Watching (#1)" in await say(f"Tell me if the price at {URL} drops below $200")
        db = get_hearth_db(env.data_dir)
        with db.lock, db.conn:
            db.conn.execute("UPDATE page_watches SET value='200.00' WHERE id=1")
        assert "Reply **yes**" in await say(PROMPT)
        (before,) = service.list_for_chat(CHAT)
        assert before["next_check"] == at(1, 17)
        assert "Already watching that (#1)" in await say("yes")
        (after,) = service.list_for_chat(CHAT)
        assert after["id"] == before["id"] and after["content"] == before["content"]
        assert after["next_check"] == at(1, 18) and fetched == [URL]

    asyncio.run(run())


@pytest.mark.parametrize("condition", ["no longer in stock", "out of stock", "not back in stock"])
def test_negated_stock_condition_does_not_offer_a_restock_watch(env, condition):
    reply = asyncio.run(chat(
        f"Every day at 6pm, watch {URL} for when it is {condition}.",
        settings=env, chat_id=CHAT, user_id=USER,
    ))
    assert "I can watch for a page change" in reply
    assert approval_gate_for(env).get_pending(CHAT) is None


@pytest.mark.parametrize("condition", ["is not below $200", "is not   under $200", "doesn't drop below $200"])
def test_negated_price_condition_does_not_offer_a_watch(env, condition):
    reply = asyncio.run(chat(
        f"Every evening, watch {URL} for when the price {condition}.",
        settings=env, chat_id=CHAT, user_id=USER,
    ))
    assert "couldn't read that price condition" in reply
    assert approval_gate_for(env).get_pending(CHAT) is None


def test_text_condition_deduplicates_case_and_whitespace(env):
    async def fetch(url):
        return "Upcoming offers"

    service = watch.WatchService(env.data_dir, fetch=fetch)

    async def run():
        for phrase, expected in [("Sale starts", "Watching (#1)"), ("sale   starts", "Already watching that (#1)")]:
            reply = await service.create(CHAT, watch.WatchArgs(url=URL, kind="appears", value=phrase))
            assert expected in reply
        assert [row["value"] for row in service.list_for_chat(CHAT)] == ["Sale starts"]

    asyncio.run(run())


def test_confirmation_outcome_and_alert_scrub_quoted_condition(env, monkeypatch):
    secret = "fixture-credential"
    markup = "<|fixture-tool-body|>"
    condition = f"api_key={secret} {markup} sale"
    now, sent = at(1, 16), []

    async def fetch(url):
        return f"<main>{escape(condition)}</main>" if now == at(1, 18) else "Upcoming offers"

    async def deliver(chat_id, reply):
        sent.append((chat_id, reply))

    service = watch.WatchService(env.data_dir, fetch=fetch, deliver=deliver, clock=lambda: now)
    monkeypatch.setattr(watch, "_ACTIVE", service)

    async def say(text):
        return await chat(text, settings=env, chat_id=CHAT, user_id=USER)

    async def run():
        nonlocal now
        prompt = await say(f'Every evening, watch {URL} for when "{condition}" appears.')
        assert "Reply **yes**" in prompt and "<REDACTED>" in prompt
        gate = approval_gate_for(env)
        pending = gate.get_pending(CHAT)
        row = gate._approval_row_by_id(pending.action_id)
        assert "api_key=<REDACTED>" in row.args["watch"]["value"]
        reissued = await say("please continue")
        assert "Reply **yes**" in reissued
        outcome = await say("yes")
        assert "Watching (#1)" in outcome
        approved = gate._approval_row_by_id(pending.action_id)
        assert approved.outcome_message is not None
        for text in (prompt, reissued, outcome, repr(row), repr(approved)):
            assert secret not in text
        for reply in (prompt, reissued, outcome, approved.outcome_message):
            assert "fixture-tool-body" not in reply
        now = at(1, 18)
        await service.check_due()
        ((recipient, alert),) = sent
        assert recipient == CHAT and 'sale" appearing' in alert and "<REDACTED>" in alert
        assert secret not in alert and "fixture-tool-body" not in alert

    asyncio.run(run())


def test_legacy_pending_watch_is_sanitized_when_reshown(env):
    value = "api_key=fixture-legacy-credential <|fixture-tool-body|> sale"
    store = ApprovalsStore.open(data_dir=env.data_dir)
    store.insert_pending(
        tool="schedule_page_watch",
        args={
            "watch": {"url": URL, "kind": "appears", "value": value},
            "schedule": {"cron_expr": "0 18 * * *", "tz": "America/New_York", "label": "Every day at 6:00 PM"},
        },
        description=f'Watch for "{value}" appearing.',
        impact="outbound",
        chat_id=CHAT,
        user_id=USER,
        extra={"confirm_prompt": f'Watch for "{value}" appearing. Reply **yes** or **no**.'},
    )
    reply = asyncio.run(chat("yes", settings=env, chat_id=CHAT, user_id=USER, trace_channel="telegram"))
    assert "Reply **yes**" in reply and "6:00 PM" in reply
    assert "<REDACTED>" in reply and "fixture-legacy-credential" not in reply
    assert "fixture-tool-body" not in reply


def test_confirmation_blocks_system_prompt_excerpt(env):
    excerpt = "You are Hearth, a private personal assistant running only on this Mac."
    reply = asyncio.run(chat(
        f'Every evening, watch {URL} for when "{excerpt}" appears.',
        settings=env, chat_id=CHAT, user_id=USER,
    ))
    assert reply == SAFE_SYSTEM_PROMPT_LEAK_REPLY
    assert approval_gate_for(env).get_pending(CHAT) is None


def test_disabled_scheduled_tasks_do_not_turn_calendar_watch_into_interval_watch(env, monkeypatch):
    monkeypatch.delenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED")
    reply = asyncio.run(chat(
        f"Watch {URL} daily at 6pm for a price below 200",
        settings=env, chat_id=CHAT, user_id=USER,
    ))
    assert "Scheduled page watches are disabled" in reply
    assert approval_gate_for(env).get_pending(CHAT) is None


@pytest.mark.parametrize("flag", [
    "HEARTH_NB_SCHEDULED_TASKS_ENABLED",
    "HEARTH_NB_SCHEDULED_PAGE_WATCH_ENABLED",
    "HEARTH_NB_WATCH_PAGE_ENABLED",
])
def test_explicitly_disabling_each_flag_before_yes_prevents_watch_creation(env, monkeypatch, flag):
    async def run():
        prompt = await chat(PROMPT, settings=env, chat_id=CHAT, user_id=USER)
        assert "Reply **yes**" in prompt
        gate = approval_gate_for(env)
        assert gate.get_pending(CHAT).action_type == "schedule_page_watch"
        monkeypatch.setenv(flag, "0")
        reply = await chat("yes", settings=env, chat_id=CHAT, user_id=USER)
        assert "Scheduled page watches are disabled" in reply
        assert watch.WatchService(env.data_dir).list_for_chat(CHAT) == []
        assert open_store(env.data_dir).list_for_chat(CHAT) == []

    asyncio.run(run())
