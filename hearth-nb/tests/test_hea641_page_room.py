"""HEA-641: a long page fills the room the model has, and links keep their room only when they are listed."""

import asyncio
from dataclasses import replace

import pytest

from hearth_nb.browser.backend import FakeBrowserBackend
from hearth_nb.browser.long_page import relevant_page_text
from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope, set_browser_session
from hearth_nb.browser.tools import BrowserOpenTool
from test_hea416_general_browser import flags  # noqa: F401

SITE = "https://site.example/"
LONG = "\n".join(f"Section {n}. Ask the desk about topic {n} on any working day." for n in range(600))
LINKS = "".join(f'<a href="/guide/{n}">Guide to topic number {n}</a>' for n in range(40))
LIMIT = 2400


@pytest.fixture(autouse=True)
def site_links(flags, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HEARTH_NB_BROWSER_SITE_LINKS_ENABLED", "1")


class LongPage(FakeBrowserBackend):
    async def open_url(self, *args, **kwargs):
        state = await super().open_url(*args, **kwargs)
        self.page = state = replace(state, full_text=LONG)
        return state


def opened(prompt):
    async def run():
        begin_browser_turn(prompt)
        browser_host_scope().tool_result_char_limit = LIMIT
        set_browser_session(LongPage(fixtures={SITE: f"<h1>Handbook</h1>{LINKS}"}))
        return str(await BrowserOpenTool().execute(url=SITE))

    return asyncio.run(run())


def test_a_page_opened_without_links_uses_the_room_for_text():
    result = opened(f"Use your browser to open {SITE} and tell me what it says.")
    assert "Links:" not in result
    assert LIMIT - 450 < len(result) <= LIMIT  # Blocks are up to 400 characters.


def test_links_keep_their_room_when_they_are_listed():
    result = opened(f"Go to {SITE} and find the page about topic number 7.")
    assert "Links:" in result and f"{SITE}guide/" in result
    assert len(result) <= LIMIT


def test_a_shorter_match_is_shown_when_a_longer_one_does_not_fit():
    blocks = ["Welcome. " + "x" * 380, "parking parking " + "y" * 380, "Parking costs $14. " + "z" * 200]
    page = "\n".join([*blocks, *(f"Other {n} " + "w" * 380 for n in range(9))])
    shown = relevant_page_text(page, "parking", max_chars=900)
    assert "$14" in shown and "parking parking" not in shown and len(shown) <= 900
