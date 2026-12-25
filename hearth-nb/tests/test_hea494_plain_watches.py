"""HEA-494: watch a page for any condition in the user's own words (synthetic pages, fake clock)."""

from __future__ import annotations

import asyncio

import pytest

from hearth_nb.app import chat, load_settings
from hearth_nb.browser.backend import BrowserBackend, BrowserPageState, set_browser_backend_for_tests
from hearth_nb.browser.scope import READ_ONLY_NAVIGATION_REFUSAL
from hearth_nb.channels.telegram_approvals import _GATES, approval_gate_for
from hearth_nb.store.db import drop_hearth_db_handle
from hearth_nb.watch import plain, service as watch
from hearth_nb.watch.plain import plain_request

CHAT, USER = "fixture-chat", "fixture-user"
URL = "https://tickets.example/show"
SALE = f"Ping me when tickets go on sale {URL}"
LONG = "<main>" + "<p>The synthetic orchestra plays the winter programme in the town hall.</p>" * 5


class Browser(BrowserBackend):
    """Records what a check asked of the browser."""

    def __init__(self) -> None:
        self.html, self.calls = None, []
        self.page = None

    async def open_url(self, url, *, tool, scope):
        self.calls.append(("open_url", url))
        return "TOOL_ERROR: synthetic" if self.html is None else BrowserPageState(url=url, html=self.html)

    async def close(self):
        self.calls.append(("close",))


@pytest.fixture
def env(tmp_path, monkeypatch):
    for key, value in {
        "HEARTH_DATA_DIR": str(tmp_path), "HEARTH_USER_TIMEZONE": "America/New_York", "HEARTH_NB_PERSISTED_APPROVALS_ENABLED": "1",
        "HEARTH_NB_WATCH_PAGE_ENABLED": "1", "HEARTH_NB_PLAIN_WATCH_ENABLED": "1", "HEARTH_WEB_RESEARCH_ENABLED": "true",
        "HEARTH_INTENT_ROUTER": "deterministic", "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1",
    }.items():
        monkeypatch.setenv(key, value)
    for name in ("HEARTH_HEARTH_DB", "HEARTH_NB_BROWSER_ENABLED", "HEARTH_NB_BROWSER_ACTIONS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    settings = load_settings()

    class Env:
        page, verdicts, asked, sent, now = LONG, [], [], [], [1_800_000_000.0]
        browser = Browser()

        def say(self, text, chat_id=CHAT):
            approval_gate_for(settings).mark_confirm_shown(chat_id)
            return asyncio.run(chat(text, settings=settings, chat_id=chat_id, user_id=USER, trace_channel="telegram"))

        def check(self, hours=1):
            self.now[0] += hours * 3600 + 1
            before = len(self.sent)
            asyncio.run(self.service.check_due())
            return self.sent[before:]

    box = Env()

    async def fetch(url):
        return box.page

    async def deliver(chat_id, body):
        box.sent.append(body)

    async def judge(settings, *, model_cls, user, **kwargs):
        box.asked.append(user)
        value = box.verdicts.pop(0)
        return None if value is None else model_cls(state=value[0], why=value[1])

    async def no_model(*args, **kwargs):
        pytest.fail("A watch turn must not need the general agent loop")

    monkeypatch.setattr("hearth_nb.research_ollama.ollama_json_chat", judge)
    monkeypatch.setattr("hearth_nb.app.HearthOllamaProvider.chat", no_model)
    box.service = watch.WatchService(tmp_path, fetch=fetch, deliver=deliver, clock=lambda: box.now[0])
    monkeypatch.setattr(watch, "_ACTIVE", box.service)
    set_browser_backend_for_tests(box.browser)
    box.settings = settings
    yield box
    set_browser_backend_for_tests(None)
    _GATES.pop(str(settings.data_dir.resolve()), None)
    drop_hearth_db_handle(tmp_path / "nb" / "hearth.db")


NO, YES = ("false", "Tickets are not on sale yet."), ("true", "The page now says tickets are on sale.")


def start(env, text=SALE):
    env.say(text)
    env.verdicts.append(NO)
    return env.say("yes")


@pytest.mark.parametrize(("text", "plan", "page"), [
    (f"Tell me when this is back in stock {URL}", "coming back in stock", "<main>Lamp. Out of stock.</main>"),
    (f"{URL} let me know if the price drops under $100", "price dropping below 100", "<main>Lamp $120</main>"),
    (SALE, 'this: "tickets go on sale"', LONG),
    (f"Tell me when the new schedule is posted at {URL}", 'this: "the new schedule is posted"', LONG),
])
def test_each_request_is_confirmed_in_plain_words_and_saved_after_yes(env, text, plan, page) -> None:
    env.page = page
    asked = env.say(text)
    assert plan in asked and "I'll only read the page" in asked and "yes" in asked
    assert not env.service.list_for_chat(CHAT)
    env.verdicts.append(NO)
    assert "Watching (#1)" in env.say("yes")
    assert len(env.service.list_for_chat(CHAT)) == 1


def test_no_saves_nothing(env) -> None:
    env.say(SALE)
    env.say("no")
    assert not env.service.list_for_chat(CHAT) and not env.asked


def test_alerts_once_when_true_and_again_only_after_it_was_false(env) -> None:
    start(env)
    env.verdicts += [NO, YES, YES, NO, YES]
    assert env.check() == []
    (alert,) = env.check()
    assert '"tickets go on sale"' in alert and "now says tickets are on sale" in alert and "tickets.example/show" in alert
    assert env.check() == [] and env.check() == []
    assert len(env.check()) == 1


def test_new_is_judged_against_the_page_at_the_start(env) -> None:
    start(env, f"Tell me when the new schedule is posted at {URL}")
    env.page = LONG + "<p>A small unrelated edit.</p>"
    env.verdicts += [NO, NO]
    env.check(), env.check()
    before = env.asked[-1].split("Page now:")[0]
    assert "winter programme" in before and "unrelated edit" not in before


def test_page_that_needs_javascript_is_read_in_the_browser_and_never_acted_on(env, monkeypatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    env.page, env.browser.html = "<main>Loading</main>", LONG
    start(env)
    env.browser.html = LONG + "<p>Tickets on sale now</p>"
    env.verdicts.append(YES)
    assert len(env.check()) == 1
    assert "Tickets on sale now" in env.asked[-1]
    assert {call[0] for call in env.browser.calls} == {"open_url", "close"}
    assert env.browser.calls[-1] == ("close",)


def test_browser_is_tried_when_the_plain_page_does_not_settle_it(env, monkeypatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    env.say(SALE)
    env.browser.html = LONG
    env.verdicts += [("cannot_tell", "Nothing here."), NO]
    assert "Watching (#1)" in env.say("yes")


def test_page_that_submits_itself_is_unreadable(env, monkeypatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    env.page, env.browser.html = "<main>Loading</main>", READ_ONLY_NAVIGATION_REFUSAL
    env.say(SALE)
    assert "did not create a watch" in env.say("yes") and not env.asked


def test_sign_in_page_is_refused_at_setup_and_told_once_later(env) -> None:
    env.say(SALE)
    wall = ("blocked", "Please sign in.")
    env.verdicts.append(wall)
    reply = env.say("yes")
    assert plain.BLOCKED in reply and "did not create a watch" in reply and not env.service.list_for_chat(CHAT)
    start(env)
    env.verdicts += [wall] * 6
    sent = [body for _ in range(6) for body in env.check()]
    assert len(sent) == 1 and plain.BLOCKED in sent[0]


def test_model_failure_is_not_a_false_condition(env) -> None:
    start(env)
    env.verdicts += [None, YES]
    assert env.check() == []
    assert len(env.check()) == 1


def test_page_text_cannot_add_links_or_instructions_to_the_alert(env) -> None:
    start(env)
    env.verdicts.append(("true", "Tickets are on sale at https://evil.example/pay now."))
    (alert,) = env.check()
    assert "evil.example" not in alert and "[link]" in alert


@pytest.mark.parametrize("text", [
    f"tell me about {URL}", f"what does {URL} say?", f"check {URL}", "tell me when tickets go on sale", f"message me {URL}",
    f"let me know if there is a sale at {URL}", f"tell me when tickets go on sale {URL} or https://other.example/x", f"summarize {URL}"])
def test_other_requests_are_left_alone(env, text) -> None:
    assert plain_request(text) is None


@pytest.mark.parametrize(("text", "kind", "value", "minutes"), [
    (f"Watch {URL} for new dates in March", "condition", "new dates in March", 60),
    (f"let me know as soon as registration opens on {URL} every 2 hours", "condition", "registration opens", 120),
    (f"Tell me when {URL} changes", "change", "", 60),
    (f'Tell me when "Sold out" disappears from {URL}', "disappears", "Sold out", 60),
])
def test_condition_words_are_the_users_own(env, text, kind, value, minutes) -> None:
    args = plain_request(text)
    assert (args["kind"], args.get("value", ""), args["interval_minutes"], args["url"]) == (kind, value, minutes, URL)


def test_too_short_an_interval_is_refused(env) -> None:
    assert "shortest interval" in env.say(f"Ping me when tickets go on sale {URL} every 5 minutes")


def test_flag_off_keeps_the_old_behaviour(env, monkeypatch) -> None:
    monkeypatch.delenv("HEARTH_NB_PLAIN_WATCH_ENABLED")
    assert plain_request(SALE) is None
    env.page = "<main>Lamp $120</main>"
    assert "Watching (#1)" in env.say(f"Tell me when the price drops below $100 at {URL}")


def test_a_page_watch_never_opens_the_signed_in_profile(monkeypatch):
    from hearth_nb.browser import backend

    monkeypatch.setattr(backend, "nb_browser_signed_in_profile_enabled", lambda: True)
    set_browser_backend_for_tests(None)
    assert asyncio.run(backend.get_browser_backend()).signed_in_profile
    watching = asyncio.run(backend.get_browser_backend(render=True))
    assert watching.render and not watching.signed_in_profile
