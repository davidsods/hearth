"""Exercise table export on a rendered Chromium document."""

import asyncio
import os

import pytest

from hearth_nb.browser.backend import BrowserPageState, PlaywrightBrowserBackend
from hearth_nb.browser.plain_open import chromium_missing
from hearth_nb.browser.scope import BrowserHostScope


def test_visible_table_csv_and_refusals(monkeypatch):
    unavailable = pytest.fail if os.environ.get("HEARTH_REQUIRE_CHROMIUM") == "1" else pytest.skip
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        unavailable("Playwright is unavailable for the rendered table test")

    url = "https://table-fixture.example.com/"
    header = "<tr><th>  Item   name </th><th>&#x200b;@Cost</th></tr>"
    row = '<tr><td>Café<span class="invisible">secret</span>, "large"</td><td> &#9; +12</td></tr>'
    table = f"""<table>{header}{row}
      <tr class="invisible"><td>Hidden row</td></tr>
      <tbody style="opacity:0"><tr><td>Hidden group</td></tr></tbody>
      <tr><td>Pen<br>Set</td><td>&#x1b;-5</td></tr>
      <tr><td>Book</td><td> &nbsp; =1+2</td></tr>
    </table>"""
    html = f'<style>.invisible {{visibility:hidden}}</style>{table}<div hidden>{table}</div>'
    html += "<script>Document.prototype.querySelectorAll = () => []</script>"
    flag = "HEARTH_NB_BROWSER_TABLE_CSV_ENABLED"
    monkeypatch.delenv(flag, raising=False)

    async def exercise():
        async with async_playwright() as playwright:
            try:
                chromium = await playwright.chromium.launch()
            except Exception as exc:
                if not chromium_missing(exc):
                    raise
                unavailable("Chromium is unavailable for the rendered table test")

            async with chromium:
                browser = PlaywrightBrowserBackend()
                # Supply the Chromium transport so the backend also runs on Linux.
                browser._context = await chromium.new_context()
                browser._page = await browser._context.new_page()

                async def open_fixture(markup):
                    await browser._page.unroute_all()
                    await browser._page.route(url, lambda route: route.fulfill(
                        content_type="text/html; charset=utf-8", body=markup,
                    ))
                    scope = BrowserHostScope(user_turn_text=f"Use the browser to open {url}")
                    assert isinstance(await browser.open_url(url, tool="browser_open", scope=scope), BrowserPageState)

                await open_fixture(html)
                assert await browser.extract_table_csv() is None
                monkeypatch.setenv(flag, "1")
                export = await browser.extract_table_csv()
                assert export is not None
                assert export.headers == ("Item name", "'\u200b@Cost")
                assert export.row_count == 3
                assert export.csv_bytes == (
                    "Item name,'\u200b@Cost\r\n"
                    "\"Café, \"\"large\"\"\",'+12\r\n"
                    "Pen Set,'\x1b-5\r\n"
                    "Book,'=1+2\r\n"
                ).encode()

                for unsupported in (
                    html + table,
                    f"<table>{header}<tr><td>Missing column</td></tr></table>",
                    f"<table>{header}<tr><td colspan=2>Spanning cell</td></tr></table>",
                    f"<table>{header}{row * 1001}</table>",
                ):
                    await open_fixture(unsupported)
                    assert await browser.extract_table_csv() is None

    asyncio.run(exercise())
