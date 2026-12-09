"""HEA-88 watch_page: hermetic (fake fetch and delivery, tmp_path, no network)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from hearth_nb.store.db import get_hearth_db, reset_hearth_db_cache_for_tests
from hearth_nb.watch import service as watch
from hearth_nb.watch.extract import looks_in_stock, main_text, read_number
from hearth_nb.watch.turn import parse_watch_request, try_watch_turn_reply

URL = "https://shop.example/item"


def page(body: str) -> str:
    return f"<html><head><title>t</title></head><body><nav>Menu 99</nav><main>{body}</main></body></html>"


class Web:
    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path
        self.html: str | None = page("<p>Version one</p>")
        self.sent: list[str] = []
        self.now = 1000.0
        self.service = self.restart()

    async def fetch(self, url: str) -> str | None:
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


def test_unreachable_alerts_once_after_three_failures(web: Web) -> None:
    web.say(f"watch {URL}")
    web.html = None
    for _ in range(2):
        web.tick()
    assert web.sent == []
    for _ in range(4):
        web.restart()
        web.tick()
    assert len(web.sent) == 1 and "3 times in a row" in web.sent[0]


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
    web.say(f"watch {URL} every 5 minutes")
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
        f"tell me about {URL}",
        f"watch the video at {URL} and summarize it",
        "let me know when you are done",
        "alert me if the temperature drops below 40",
        f"don't watch {URL}",
    ],
)
def test_other_messages_are_not_watch_requests(text: str) -> None:
    assert parse_watch_request(text) is None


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


def test_chat_answers_watch_turn_without_model(web: Web, monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.app import chat, load_settings
    from tests.e2e.fake_ollama import FakeOllamaServer

    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        monkeypatch.setenv("HOME", str(web.dir))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(web.dir / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
        reply = asyncio.run(chat(f"watch {URL}", settings=load_settings(), chat_id="1"))
        assert reply.startswith("Watching (#1)")
        assert server.state.chat_requests == []
    finally:
        server.stop()


def test_extraction() -> None:
    html = page("<h1>Widget</h1>\n<p>Costs\n <b>$1,234.50</b></p><script>var x=1</script>")
    assert main_text(html) == "Widget\nCosts $1,234.50"
    assert read_number(main_text(html), price=True) == 1234.5
    assert not looks_in_stock("Currently out of stock. Buy now") and looks_in_stock("In stock")
