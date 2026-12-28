"""HEA-608: Hearth reads simple pages without Chromium and says plainly when it needs it."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import pytest

from hearth_nb.browser import backend as browser_backend
from hearth_nb.browser import install
from hearth_nb.browser.evidence import PAGE_NO_BROWSER, page_failure
from hearth_nb.browser.page_scripts import NO_SCRIPTS_NOTE
from hearth_nb.browser.plain_open import chromium_missing
from hearth_nb.browser.runtime import begin_browser_turn, browser_session, close_browser_turn_session
from hearth_nb.browser.tools import BrowserFindLinksTool, BrowserOpenTool, BrowserReadTool
from hearth_nb.web_search_runtime import HttpsFetchResult, install_eval_web_transport

_SITE = "https://fernway.example"
_MISSING = "BrowserType.launch_persistent_context: Executable doesn't exist at /none/chrome\nPlease run the following command"


class _Chromium:
    launches = 0

    async def launch_persistent_context(self, **kwargs):
        type(self).launches += 1
        raise RuntimeError(_MISSING)


class _Playwright:
    chromium = _Chromium()

    async def start(self):
        return self

    async def stop(self):
        pass


@pytest.fixture
def chat(monkeypatch, tmp_path):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.setattr("playwright.async_api.async_playwright", _Playwright)
    monkeypatch.setattr(_Chromium, "launches", 0)
    if sys.platform != "darwin":
        class MacOS:
            platform = "darwin"

            def __getattr__(self, name):
                return getattr(sys, name)

        monkeypatch.setattr(browser_backend, "sys", MacOS())
    fetched: list[str] = []

    def run(request, url, page, *tools, final_url=None, status=None):
        async def fetch(target):
            fetched.append(target)
            return HttpsFetchResult(ok=page is not None, text=page or "", status_code=status, final_url=final_url or target)

        async def turn():
            install_eval_web_transport(fetch=fetch)
            begin_browser_turn(request)
            try:
                results = [str(await BrowserOpenTool().execute(url=url))]
                results += [str(await tool().execute()) for tool in tools]
                session = browser_session()
                assert await session.action_snapshot("#name") is None
                assert not session.scripts_ran
                return results
            finally:
                await close_browser_turn_session()

        return asyncio.run(turn())

    run.fetched = fetched
    return run


def test_reads_a_page_and_its_links(chat, monkeypatch):
    # Otherwise the reader goes first and Chromium is never tried (HEA-654).
    monkeypatch.setenv("HEARTH_NB_BROWSER_SITE_LINKS_ENABLED", "0")
    opened, read, links = chat(
        f"Open {_SITE}/ and tell me the hours", f"{_SITE}/",
        '<h1>Fernway Supply</h1><p>Open 9 to 6</p><a href="/returns">Return policy</a>', BrowserReadTool, BrowserFindLinksTool,
    )
    assert "Open 9 to 6" in opened and "Open 9 to 6" in read
    assert f"Return policy: {_SITE}/returns" in links
    assert _Chromium.launches == 1  # A missing browser isn't tried again.


def test_edit_request_says_the_browser_is_missing(chat):
    opened, = chat(f'Open {_SITE}/signup and fill #name with "Rowan"', f"{_SITE}/signup", '<input id="name">')
    assert PAGE_NO_BROWSER in opened and "dead or unreachable" not in opened
    assert chat.fetched == []


def test_page_that_needs_scripts_says_so(chat):
    opened, = chat(f"Open {_SITE}/price and tell me the price", f"{_SITE}/price", "<p>Loading</p><script>go()</script>")
    assert NO_SCRIPTS_NOTE in opened


@pytest.mark.parametrize("status,reason", [(404, page_failure(404)), (None, PAGE_NO_BROWSER)])
def test_failed_fetch_gives_the_real_reason(chat, status, reason):
    opened, = chat(f"Open {_SITE}/gone and summarize it", f"{_SITE}/gone", None, status=status)
    assert reason in opened


def test_redirect_to_a_private_address_is_refused(chat):
    opened, = chat(f"Open {_SITE}/ and summarize it", f"{_SITE}/", "<p>Router admin</p>", final_url="https://192.168.1.1/admin")
    assert "private address" in opened and "Router admin" not in opened


@pytest.mark.parametrize("final_url", [f"{_SITE}/new", "https://www.fernway.example/"])
def test_ordinary_redirect_is_followed(chat, final_url):
    opened, links = chat(f"Open {_SITE}/old and summarize it", f"{_SITE}/old",
                         '<p>We moved here</p><a href="/returns">Returns</a>', BrowserFindLinksTool, final_url=final_url)
    assert "We moved here" in opened
    assert f"{final_url.rpartition('/')[0]}/returns" in links


def test_contacted_hosts_are_logged(chat, monkeypatch, tmp_path):
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    chat(f"Open {_SITE}/ and summarize it", f"{_SITE}/", "<p>Hello</p>", final_url="https://www.fernway.example/")
    hosts = [row["host"] for row in map(json.loads, log.read_text().splitlines()) if row["kind"] == "browser_request"]
    assert hosts == ["fernway.example", "www.fernway.example"]


def test_sign_in_page_still_hands_off(chat):
    opened, = chat(f"Open {_SITE}/members and read it", f"{_SITE}/members",
                   '<h1>Member area</h1><form method="post"><input name="user"><input type="password" name="pw"></form>')
    assert "Manual step" in opened


def test_other_launch_errors_are_not_treated_as_missing():
    assert chromium_missing(RuntimeError(_MISSING))
    assert not chromium_missing(RuntimeError("Target page, context or browser has been closed"))


def test_every_browser_part_must_be_installed(monkeypatch, tmp_path):
    parts = [tmp_path / "chromium-1", tmp_path / "chromium_headless_shell-1"]
    plan = "".join(f"browser: x\n  Install location:    {part}\n" for part in parts)
    monkeypatch.setattr(install.subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=plan))
    for part in parts:
        assert not install.chromium_installed()
        part.mkdir()
        (part / "INSTALLATION_COMPLETE").touch()
    assert install.chromium_installed()


def test_install_command(monkeypatch, capsys):
    calls, present = [], iter([False, True])
    monkeypatch.setattr(install.sys, "platform", "darwin")
    monkeypatch.setattr(install, "chromium_installed", lambda: next(present))
    monkeypatch.setattr(install.subprocess, "run", lambda args, **kw: calls.append(args) or subprocess.CompletedProcess(args, 0))
    assert install.run_browser_cli(["install"]) == 0
    assert calls == [[sys.executable, "-m", "playwright", "install", "chromium"]]
    assert "Hearth's browser is installed." in capsys.readouterr().out


def test_install_command_reports_failure_and_skips_when_present(monkeypatch, capsys):
    monkeypatch.setattr(install.sys, "platform", "darwin")
    monkeypatch.setattr(install.subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 1))
    monkeypatch.setattr(install, "chromium_installed", lambda: False)
    assert install.run_browser_cli(["install"]) == 1
    monkeypatch.setattr(install, "chromium_installed", lambda: True)
    assert install.run_browser_cli(["install"]) == 0
    assert "already installed" in capsys.readouterr().out
    assert install.run_browser_cli([]) == 2


@pytest.mark.parametrize("present,words", [(True, "is installed"), (False, install.INSTALL_COMMAND)])
def test_doctor_reports_the_browser_without_failing(monkeypatch, present, words):
    from hearth_nb.doctor import _check_browser

    monkeypatch.setattr(install, "chromium_installed", lambda: present)
    result = _check_browser()
    assert result.ok and words in result.detail
