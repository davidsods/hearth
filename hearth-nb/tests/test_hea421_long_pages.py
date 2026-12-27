"""HEA-421: long pages, closed sections and paginated lists are read without changing the page."""

import asyncio
from dataclasses import replace

import pytest

from hearth_nb.browser.backend import FakeBrowserBackend, PlaywrightBrowserBackend
from hearth_nb.browser.long_page import _BLOCK_CHARS, _GAP, _NOTE, relevant_page_text
from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope, set_browser_session
from hearth_nb.browser.tools import BrowserExtractTool, BrowserOpenTool, BrowserReadTool
from test_hea416_general_browser import flags  # noqa: F401

SITE = "https://site.example/"
FILLER = "\n".join(f"Section {n}. Ask the desk about topic {n} on any working day." for n in range(600))
LONG = f"Member handbook\n{FILLER}\nOvernight parking costs $14 per night.\n{FILLER}"
ASK = f"Use your browser to open {SITE} and tell me how much overnight parking costs."


@pytest.fixture(autouse=True)
def site_links(flags, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HEARTH_NB_BROWSER_SITE_LINKS_ENABLED", "1")


class LongPage(FakeBrowserBackend):
    async def open_url(self, *args, **kwargs):
        state = await super().open_url(*args, **kwargs)
        if not isinstance(state, str):
            self.page = state = replace(state, full_text=LONG)
        return state


def test_short_page_is_unchanged():
    assert relevant_page_text("One line.", "anything", max_chars=100) == "One line."


def test_long_page_shows_the_opening_and_the_answer_and_says_it_is_partial():
    shown = relevant_page_text(LONG, ASK, max_chars=3000)
    assert len(shown) <= 3000 and shown.startswith(_NOTE) and _GAP in shown
    assert "Member handbook" in shown and "$14" in shown


def test_table_rows_stay_whole_and_keep_their_headings():
    rows = [f"Room {n}\t{n % 5}\t{8 + n % 4}:{n % 60:02d} AM\t${90 + n}" for n in range(1, 900)]
    table = "\n".join(["Room\tBeds\tCheckout\tPrice", *rows])
    shown = relevant_page_text(table, "checkout time for Room 647", max_chars=2000)
    assert rows[646] in shown.splitlines() and "Room\tBeds\tCheckout\tPrice" in shown
    assert set(shown.splitlines()) - {_NOTE, _GAP} <= set(table.splitlines())


def test_one_very_long_line_is_split_between_words():
    shown = relevant_page_text("word " * 5000 + "parking costs $14", "parking", max_chars=1500)
    assert "parking costs $14" in shown and max(map(len, shown.splitlines())) <= _BLOCK_CHARS


def use(prompt, *steps):
    async def run():
        begin_browser_turn(prompt)
        set_browser_session(LongPage(fixtures={SITE: "<h1>Member handbook</h1>"}))
        return [str(await tool.execute(**args)) for tool, args in steps], browser_host_scope()

    return asyncio.run(run())


def test_tools_reach_the_answer_within_the_result_limit():
    (opened, read, found), scope = use(
        ASK, (BrowserOpenTool(), {"url": SITE}), (BrowserReadTool(), {}), (BrowserExtractTool(), {"query": "$14"}),
    )
    assert all("$14" in result and len(result) <= 4000 for result in (opened, read, found))
    assert [obs.outcome for obs in scope.page_observations] == ["text"] * 3


def test_actions_flag_off_keeps_the_old_text(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")
    (opened,), _ = use(ASK, (BrowserOpenTool(), {"url": SITE}))
    assert "$14" not in opened and _NOTE not in opened


def test_next_page_link_from_an_open_can_be_followed_but_a_guess_cannot():
    pages = {SITE + "1": '<p>One</p><a href="/2">Next page</a>', SITE + "2": '<p>Two</p><a href="/3">Next page</a>', SITE + "9": "<p>Nine</p>"}

    async def run():
        begin_browser_turn(f"Use your browser to open {SITE}1 and tell me which desks cost under $500.")
        set_browser_session(FakeBrowserBackend(fixtures=pages))
        scope, results = browser_host_scope(), []
        for path in ("1", "2", "9"):
            result = str(await BrowserOpenTool().execute(SITE + path))
            scope.confirm_link_listings([{"role": "tool", "name": "browser_open", "content": result}])
            results.append(result)
        return results

    first, second, guess = asyncio.run(run())
    assert f"Next page: {SITE}2" in first and "Two" in second
    assert "Nine" not in guess and "TOOL_ERROR" in guess


CLOSED = """<h1>Help</h1><details id=d><summary>Returns</summary><p>Return tools within 45 days.</p></details>
<button aria-expanded=false aria-controls=p>Shipping</button><div id=p hidden>Orders leave in 2 days.<script>x=1</script></div>
<details hidden><summary>Staff</summary>Never shown text</details><div hidden>Plain hidden text</div>
<script>window.changes = 0; document.addEventListener('toggle', () => changes++, true); document.addEventListener('click', () => changes++, true)</script>"""


def test_closed_sections_are_read_without_opening_them():
    playwright = pytest.importorskip("playwright.async_api")

    async def run():
        async with playwright.async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except playwright.Error:
                pytest.skip("Chromium is not installed")
            backend = PlaywrightBrowserBackend()
            backend._page = await browser.new_page()
            await backend._page.set_content(CLOSED)
            text = await backend._with_collapsed_text("Help")
            state = await backend._page.evaluate("[changes, document.getElementById('d').open, document.getElementById('p').hidden]")
            await browser.close()
            return text, state

    text, state = asyncio.run(run())
    assert "Returns: Return tools within 45 days." in text and "Shipping: Orders leave in 2 days." in text
    assert "Never shown" not in text and "Plain hidden" not in text and "x=1" not in text
    assert state == [0, False, True]
