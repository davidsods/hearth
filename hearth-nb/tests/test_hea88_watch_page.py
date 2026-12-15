"""HEA-88 watch_page: hermetic (fake fetch and delivery, tmp_path, no network)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from hearth_nb.store.db import get_hearth_db, reset_hearth_db_cache_for_tests
from hearth_nb.watch import service as watch
from hearth_nb.watch.extract import looks_in_stock, main_text, read_number
from hearth_nb.watch.privacy import redact_watch_text
from hearth_nb.watch.turn import parse_watch_request, try_watch_turn_reply

URL = "https://shop.example/item"


def page(body: str) -> str:
    return f"<html><head><title>t</title></head><body><nav>Menu 99</nav><main>{body}</main></body></html>"


class Web:
    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path
        self.html: str | None = page("<p>Version one</p>")
        self.fetched: list[str] = []
        self.sent: list[str] = []
        self.now = 1000.0
        self.service = self.restart()

    async def fetch(self, url: str) -> str | None:
        self.fetched.append(url)
        return self.html

    async def deliver(self, chat_id: str, body: str) -> None:
        self.sent.append(body)

    def restart(self) -> watch.WatchService:
        reset_hearth_db_cache_for_tests()
        self.service = watch._ACTIVE = watch.WatchService(
            self.dir, fetch=self.fetch, deliver=self.deliver, clock=lambda: self.now
        )
        return self.service

    def say(self, text: str) -> str | None:
        settings = SimpleNamespace(data_dir=self.dir)
        return asyncio.run(try_watch_turn_reply(text, settings=settings, chat_id="1"))

    def tick(self) -> None:
        self.now += 3600
        asyncio.run(self.service.check_due())


@pytest.fixture
def web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HEARTH_NB_WATCH_PAGE_ENABLED", "1")
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "true")
    monkeypatch.setattr(watch, "_ACTIVE", None)
    yield Web(tmp_path)


def test_one_alert_per_change_across_restarts(web: Web) -> None:
    assert "Watching (#1)" in web.say(f"watch {URL}")
    assert "Already watching" in web.say(f"watch {URL}")
    web.tick()
    assert web.sent == []
    web.html = page("<p>Version two</p>")
    web.tick()
    web.restart()
    web.tick()
    assert len(web.sent) == 1
    assert "Removed: Version one\nAdded: Version two" in web.sent[0] and URL in web.sent[0]
    web.html = page("<p>Version one</p>")
    web.tick()
    assert len(web.sent) == 2


def test_watch_compares_and_stores_redacted_page_content(web: Web) -> None:
    def page_with_credentials(version: str, credential: str) -> str:
        return page(
            f"<p>Version {version}</p><p>api_key: {credential}</p>"
            f"<p>Download https://example.com/file?signature={credential}</p>"
        )

    web.html = page_with_credentials("one", "sk-test-0000")
    assert "Watching (#1)" in web.say(f"watch {URL}")
    safe_content = "\napi_key=<REDACTED>\nDownload https://example.com/file"
    assert web.service.list_for_chat("1")[0]["content"] == f"Version one{safe_content}"

    web.restart()
    web.html = page_with_credentials("one", "sk-test-0001")
    web.tick()
    assert web.sent == []

    web.html = page_with_credentials("two", "sk-test-0002")
    web.tick()
    assert len(web.sent) == 1
    assert "Removed: Version one\nAdded: Version two" in web.sent[0]
    assert "sk-test-" not in web.sent[0]
    assert web.service.list_for_chat("1")[0]["content"] == f"Version two{safe_content}"


@pytest.mark.parametrize(
    "query",
    [
        f"page=2&{key}=sk-test-0000"
        for key in (
            "token", "key", "api_key", "ApiKey", "secret", "password", "auth", "access_token",
            "sig", "signature", "session", "code", "%61ccess%5FToken", "X-Amz-Signature",
        )
    ] + ["page=2;SIG=sk-test-0000", "token=", "q=Bearer%20sk-test-0000"],
)
def test_watch_rejects_credential_query_before_fetch(web: Web, query: str) -> None:
    assert web.say(f"watch {URL}?{query}") == (
        "Remove the credential from the URL and send the page link again."
    )
    assert web.fetched == []
    assert web.service.list_for_chat("1") == []


def test_watch_preserves_public_query_for_page_selection(web: Web) -> None:
    link = f"{URL}?page=2&sort=recent"
    assert web.say(f"watch {link}").endswith(link)
    assert web.fetched == [link]
    assert web.service.list_for_chat("1")[0]["url"] == link
    web.html = page("<p>Version two</p>")
    web.tick()
    assert web.fetched == [link, link]
    assert web.sent[0].endswith(link)


def test_legacy_credential_url_is_hidden_from_alerts_and_replies(web: Web) -> None:
    web.say(f"watch {URL}")
    db = get_hearth_db(web.dir)
    db.conn.execute(
        "UPDATE page_watches SET url=?, content=? WHERE id=1",
        (f"{URL}?page=2&Sig=sk-test-0000", "Version one\napi_key: sk-test-0001"),
    )
    db.conn.commit()
    for _ in range(3):
        web.tick()
    assert web.fetched == [URL]
    assert len(web.sent) == 1 and web.sent[0].endswith(URL)
    assert "sk-test-" not in web.sent[0]
    assert "sk-test-" not in web.say("list watches")
    assert web.service.list_for_chat("1")[0]["content"] == "Version one\napi_key=<REDACTED>"
    assert web.say("stop watching #1") == f"Stopped watching:\n{URL}"


def test_unreachable_alerts_once_after_three_failures(web: Web) -> None:
    assert "Watching (#1)" in web.say(f"watch {URL}")
    web.html = None
    for failures in range(1, 6):
        web.tick()
        web.restart()
        row = web.service.list_for_chat("1")[0]
        assert row["failures"] == failures
        assert row["content"] == "Version one"
        assert len(web.sent) == (0 if failures < 3 else 1)
    assert web.fetched == [URL] * 6
    assert "3 times in a row" in web.sent[0]


@pytest.mark.parametrize("initial_failures", [2, 4])
def test_success_resets_unreachable_alert_streak(web: Web, initial_failures: int) -> None:
    assert "Watching (#1)" in web.say(f"watch {URL}")
    original_html = web.html
    web.html = None
    for _ in range(initial_failures):
        web.tick()
    previous_alerts = web.sent.copy()
    assert len(previous_alerts) == (0 if initial_failures == 2 else 1)

    web.html = original_html
    web.tick()
    web.restart()
    assert web.service.list_for_chat("1")[0]["failures"] == 0
    assert web.sent == previous_alerts

    web.html = None
    for _ in range(2):
        web.tick()
        assert web.sent == previous_alerts
    web.tick()
    assert len(web.sent) == len(previous_alerts) + 1
    assert "3 times in a row" in web.sent[-1]


def test_failed_delivery_is_retried(web: Web) -> None:
    web.say(f"watch {URL}")
    web.html = page("<p>Version two</p>")

    async def down(chat_id: str, body: str) -> None:
        raise OSError("telegram down")

    web.service.deliver = down
    web.tick()
    web.service.deliver = web.deliver
    web.tick()
    assert len(web.sent) == 1


def test_price_threshold_alerts_on_crossing_only(web: Web) -> None:
    web.html = page("<p>Price: <s>$90.00</s> $60.00</p>")
    reply = web.say(f"alert me if the price at {URL} drops below $50")
    assert "current value as 60" in reply
    for price in ("55", "45", "40", "70", "30"):
        web.html = page(f"<p>Price: ${price}</p>")
        web.tick()
    assert [m.split("Current value: ")[1].split("\n")[0] for m in web.sent] == ["45.", "30."]


def test_text_and_stock_conditions(web: Web) -> None:
    web.html = page("<p>Sold out</p>")
    web.say(f"tell me when {URL} is back in stock")
    web.say(f'let me know when "Sold out" disappears from {URL}')
    web.html = page("<button>Add to cart</button>")
    web.tick()
    web.tick()
    assert len(web.sent) == 2


def test_list_and_stop(web: Web) -> None:
    assert web.say("list watches") == "You have no page watches."
    web.say(f"watch {URL} every 15 minutes")
    web.say("watch https://news.example/results")
    listing = web.say("list my watches")
    assert "every 15 minutes" in listing and "news.example" in listing
    assert "More than one" in web.say("stop watching example")
    assert web.say("stop watching shop.example") == f"Stopped watching:\n{URL}"
    assert "not watching anything" in web.say("stop watching shop.example")
    web.say("stop watching all")
    assert web.say("show watches") == "You have no page watches."


def test_honest_failures_create_nothing(web: Web) -> None:
    web.html = None
    assert "did not create a watch" in web.say(f"watch {URL}")
    web.html = page("<p>No amounts here</p>")
    assert "couldn't find a price" in web.say(f"tell me if the price of {URL} goes under $5")
    assert "couldn't set that watch" in web.say("watch https://user:pw@shop.example/")
    assert "Send me one page link" in web.say("tell me when this is back in stock")
    assert web.say("list watches") == "You have no page watches."


@pytest.mark.parametrize(
    "text",
    [
        f"summarize {URL}",
        f"check {URL}",
        f"check {URL} and tell me what changed",
        f"check {URL} every hour for broken links",
        f"tell me about {URL}",
        f"watch the video at {URL} and summarize it",
        "let me know when you are done",
        "alert me if the temperature drops below 40",
        f"don't watch {URL}",
        "tell me about the latest updates at https://example.com",
        f"Tell me what changed in {URL}",
        f"let me know what's changed on {URL}",
        f"tell me about {URL} when you can, especially updates",
        f"tell me when {URL} was last updated",
        f"tell me if {URL} has changed",
        f"let me know if there are any updates at {URL}",
        f"tell me if {URL} is in stock",
    ],
)
def test_other_messages_are_not_watch_requests(text: str) -> None:
    assert parse_watch_request(text) is None


@pytest.mark.parametrize(
    "text",
    [
        f"tell me when {URL} changes",
        f"Tell me when {URL} changes.",
        f"can you let me know if {URL} changes?",
        f"let me know whenever {URL} updates",
        f"tell me as soon as {URL} is updated",
        f"let me know the next time {URL} changes",
        f"tell me every day if {URL} changes",
        f"tell me, when {URL} changes",
    ],
)
def test_future_event_wording_creates_a_change_watch(web: Web, text: str) -> None:
    assert web.say(text).startswith("Watching (#1) for any change")
    assert [(row["kind"], row["url"]) for row in web.service.list_for_chat("1")] == [("change", URL)]


@pytest.mark.parametrize(
    "text",
    [
        f"watch {URL} every 5 minutes",
        f"Watch {URL} for changes every minute",
        f"Watch {URL} for changes every 30 seconds",
        f"tell me when {URL} changes, check every 14 mins",
        f"create a watch for {URL} every 10 minutes",
        "tell me when this is back in stock, check every 5 minutes",
    ],
)
def test_interval_under_minimum_is_refused_and_creates_nothing(web: Web, text: str) -> None:
    assert web.say(text) == "The shortest interval is 15 minutes, so I did not create a watch."
    assert web.fetched == []
    assert web.say("list watches") == "You have no page watches."


@pytest.mark.parametrize(
    "text",
    [
        f"Create a watch for {URL}",
        f"create a page watch on {URL}",
        f"Can you set up a watch for {URL}?",
        f"add a new page watch for {URL} every 15 minutes",
        f"start watching {URL}",
    ],
)
def test_create_watch_wording_is_handled_without_the_model(web: Web, text: str) -> None:
    assert web.say(text).startswith("Watching (#1) for any change")
    assert [(row["kind"], row["url"]) for row in web.service.list_for_chat("1")] == [("change", URL)]


def test_create_page_watch_without_a_link_asks_for_one(web: Web) -> None:
    assert "Send me one page link" in web.say("create a page watch")
    assert parse_watch_request("add a watch to my shopping list") is None
    assert parse_watch_request("start watching Severance") is None


def test_flag_off_is_inert(web: Web, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("HEARTH_NB_WATCH_PAGE_ENABLED")
    monkeypatch.setattr(watch, "_ACTIVE", None)
    assert web.say(f"watch {URL}") is None and web.say("list watches") is None
    other = tmp_path / "off"
    asyncio.run(watch.ensure_watch_delivery(SimpleNamespace(data_dir=other), web.deliver))
    assert watch._ACTIVE is None and not other.exists()
    reset_hearth_db_cache_for_tests()
    tables = get_hearth_db(other).conn.execute("SELECT name FROM sqlite_master").fetchall()
    assert "page_watches" not in [row[0] for row in tables]


def test_scheduler_starts_and_stops(web: Web) -> None:
    async def run() -> None:
        await watch.ensure_watch_delivery(SimpleNamespace(data_dir=web.dir), web.deliver)
        assert watch._ACTIVE is not None and watch._ACTIVE._cron is not None
        await watch.stop_watch_cron()
        assert watch._ACTIVE is None

    asyncio.run(run())


def test_default_fetch_goes_through_guarded_path(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb import web_search_runtime

    seen: list[tuple[str, int]] = []

    def fake(url: str, *, max_bytes: int) -> web_search_runtime.HttpsFetchResult:
        seen.append((url, max_bytes))
        return web_search_runtime.HttpsFetchResult(ok=True, text="<p>hi</p>")

    monkeypatch.setattr(web_search_runtime, "fetch_https_page_sync_result", fake)
    assert asyncio.run(watch.fetch_page_html(URL)) == "<p>hi</p>"
    assert seen == [(URL, 2_000_000)]


@pytest.mark.parametrize("model", ["gpt-oss:20b", "llama3.2"])
def test_chat_routes_common_watch_phrasings_before_model_routing(
    web: Web, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    from hearth_nb import tracing
    from hearth_nb.app import chat, load_settings

    async def unexpected_model_call(*args, **kwargs):
        pytest.fail("A page-watch turn must not call the model")

    monkeypatch.setattr(
        "hearth_nb.intent_router_ollama.classify_turn_intent_ollama", unexpected_model_call
    )
    monkeypatch.setattr("hearth_nb.app.HearthOllamaProvider.chat", unexpected_model_call)
    monkeypatch.setenv("HOME", str(web.dir))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(web.dir / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", model)
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "hybrid")
    monkeypatch.setenv("HEARTH_TRACING", "1")
    settings = load_settings()

    assert asyncio.run(chat("Tell me when this is back in stock", settings=settings, chat_id="1")) == (
        "Send me one page link in the same message and I'll watch it."
    )
    assert web.fetched == []
    for chat_id, prompt, interval in (
        ("1", f"Could you keep tabs on {URL}?", 60),
        ("2", f"Please check {URL} every 30 minutes and let me know if anything changes.", 30),
        ("3", f"Watch {URL} for changes every 15 minutes", 15),
    ):
        reply = asyncio.run(chat(prompt, settings=settings, chat_id=chat_id))
        assert reply.startswith("Watching (#")
        assert [(row["kind"], row["url"], row["interval_min"]) for row in web.service.list_for_chat(chat_id)] == [
            ("change", URL, interval)
        ]
    assert web.fetched == [URL] * 3
    assert asyncio.run(chat("stop watching shop.example", settings=settings, chat_id="1")) == (
        f"Stopped watching:\n{URL}"
    )
    assert asyncio.run(chat("list watches", settings=settings, chat_id="1")) == "You have no page watches."
    traces = tracing.get_tracing(settings).store.recent_turns(limit=6)
    assert [trace["tools_invoked"] for trace in traces] == [["watch_page"]] * 6


def test_chat_handles_watch_urls_without_model(web: Web, monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from openai import AsyncOpenAI

    from hearth_nb import tracing
    from hearth_nb.app import chat, load_settings
    from hearth_nb.thread_history import ThreadHistory

    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    def client(**kwargs):
        return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))

    monkeypatch.setattr("nanobot.providers.openai_compat_provider.AsyncOpenAI", client)
    monkeypatch.setenv("HOME", str(web.dir))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(web.dir / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
    monkeypatch.setenv("HEARTH_TRACING", "1")
    settings = load_settings()
    reply = asyncio.run(chat(f"watch {URL}", settings=settings, chat_id="1"))
    assert reply.startswith("Watching (#1)")

    reply = asyncio.run(chat(f"create a watch for {URL}", settings=settings, chat_id="2"))
    assert reply.startswith("Watching (#2)")
    reply = asyncio.run(chat(f"watch {URL} every 5 minutes", settings=settings, chat_id="3"))
    assert reply == "The shortest interval is 15 minutes, so I did not create a watch."
    assert web.service.list_for_chat("3") == []
    web.fetched.pop()

    reply = asyncio.run(chat(f"watch {URL}?sig=sk-test-0000", settings=settings, chat_id="1"))
    assert reply == "Remove the credential from the URL and send the page link again."
    assert requests == []
    assert web.fetched == [URL]
    trace = tracing.get_tracing(settings).store.recent_turns(limit=1)[0]
    assert trace["user_message"] == f"watch {URL}"
    history = ThreadHistory(settings.data_dir / "nb", "1", settings.ollama_num_ctx).messages(10_000)
    assert history[-2] == {"role": "user", "content": f"watch {URL}"}
    assert all("sk-test-0000" not in message["content"] for message in history)


@pytest.mark.parametrize("secret", ["api_key=sk-test-0000", "Bearer sk-test-0000", "555-010-0199"])
@pytest.mark.parametrize("limit", [100_000, 200_000])
def test_truncation_never_keeps_part_of_a_secret(secret: str, limit: int) -> None:
    for kept in range(1, len(secret)):
        # The secret straddles the limit, with `kept` of its characters before it.
        filler = ("word " * (limit // 5))[: limit - kept - 1] + " "
        text = main_text(filler + secret + " tail")
        assert len(text) <= 100_000
        assert "sk-" not in text and "555" not in text
        assert redact_watch_text(text) == text  # stored content is redacted again on each check


def test_extraction() -> None:
    html = page("<h1>Widget</h1>\n<p>Costs\n <b>$1,234.50</b></p><script>var x=1</script>")
    assert main_text(html) == "Widget\nCosts $1,234.50"
    assert read_number(main_text(html), price=True) == 1234.5
    assert not looks_in_stock("Currently out of stock. Buy now") and looks_in_stock("In stock")


TELEGRAM_WATCH_URL = "https://example.com/"
TELEGRAM_WATCH_PROMPT = "Tell me on Telegram if https://example.com/ changes. Check once an hour."


@pytest.mark.parametrize(
    ("text", "minutes"),
    [
        (TELEGRAM_WATCH_PROMPT, 60),
        (f"Let me know via Telegram when {TELEGRAM_WATCH_URL} changes, once a day", 1440),
        (f"Alert me in Telegram if {TELEGRAM_WATCH_URL} changes. Check once per hour.", 60),
        (f"Notify me by Telegram when {TELEGRAM_WATCH_URL} changes, once per day", 1440),
        (f"Tell me here if {TELEGRAM_WATCH_URL} changes. Check every 30 minutes.", 30),
        (f"Let me know on here when {TELEGRAM_WATCH_URL} changes", 60),
    ],
)
def test_watch_channel_and_cadence_phrasing(text: str, minutes: int) -> None:
    assert parse_watch_request(text) == (
        {"url": TELEGRAM_WATCH_URL, "kind": "change", "interval_minutes": minutes},
        "",
    )


def test_quoted_watch_target_can_contain_cadence_words() -> None:
    text = f'Let me know on Telegram when "once a day" appears on {TELEGRAM_WATCH_URL}. Check every 30 minutes.'
    assert parse_watch_request(text) == (
        {"url": TELEGRAM_WATCH_URL, "kind": "appears", "value": "once a day", "interval_minutes": 30},
        "",
    )


@pytest.mark.parametrize(
    "text",
    [
        "Tell me on Telegram what time it is",
        "Tell me on Telegram if it rained yesterday",
        f"Tell me on Telegram if {TELEGRAM_WATCH_URL} was updated yesterday",
        f"Tell me on Telegram if {TELEGRAM_WATCH_URL} has changed",
        "Tell me on Telegram if anything changes. Check once an hour.",
    ],
)
def test_watch_channel_phrase_still_requires_a_future_page_event(text: str) -> None:
    assert parse_watch_request(text) is None


@pytest.mark.parametrize(
    "text",
    [
        f"Check {TELEGRAM_WATCH_URL} once every 2 minutes",
        f"Tell me on Telegram if {TELEGRAM_WATCH_URL} changes. Check once every 2 minutes.",
    ],
)
def test_once_every_interval_under_minimum_is_refused(web: Web, text: str) -> None:
    assert web.say(text) == "The shortest interval is 15 minutes, so I did not create a watch."
    assert web.fetched == []
    assert web.service.list_for_chat("1") == []


def test_chat_creates_lists_and_stops_telegram_watch(
    web: Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.app import chat, load_settings

    async def unexpected_model_call(*args, **kwargs):
        pytest.fail("A page-watch turn must not call the model")

    monkeypatch.setattr(
        "hearth_nb.intent_router_ollama.classify_turn_intent_ollama", unexpected_model_call
    )
    monkeypatch.setattr("hearth_nb.app.HearthOllamaProvider.chat", unexpected_model_call)
    monkeypatch.setenv("HOME", str(web.dir))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(web.dir / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "hybrid")
    settings = load_settings()

    reply = asyncio.run(chat(TELEGRAM_WATCH_PROMPT, settings=settings, chat_id="1"))
    assert reply.startswith("Watching (#1) for any change")
    listing = asyncio.run(chat("list watches", settings=settings, chat_id="1"))
    assert f"every 60 minutes: {TELEGRAM_WATCH_URL}" in listing
    assert asyncio.run(chat("Stop watching example.com.", settings=settings, chat_id="1")) == (
        f"Stopped watching:\n{TELEGRAM_WATCH_URL}"
    )
    assert asyncio.run(chat("list watches", settings=settings, chat_id="1")) == "You have no page watches."
    assert web.fetched == [TELEGRAM_WATCH_URL]
