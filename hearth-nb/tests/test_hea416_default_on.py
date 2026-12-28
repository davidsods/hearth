"""HEA-416: the browser is on by default, with safe limits on where that default applies."""

from __future__ import annotations

import asyncio

import pytest

from hearth_nb.browser import backend as browser_backend
from hearth_nb.browser.content import BROWSER_TRUNCATION_MARKER
from hearth_nb.browser.evidence import LONG_PAGE_GAP, LONG_PAGE_NOTE, PAGE_NO_BROWSER, visible_char_count
from hearth_nb.browser.flags import nb_browser_enabled
from hearth_nb.flags import (
    FLAG_REGISTRY, nb_browser_actions_enabled, nb_browser_form_controls_enabled, nb_browser_signed_in_profile_enabled,
    nb_browser_site_links_enabled, nb_browser_takeover_enabled,
)
from hearth_nb.tools.pool import build_hearth_tool_pool

_FLAGS = [name for name in FLAG_REGISTRY if name.startswith("HEARTH_NB_BROWSER_")]


@pytest.fixture(autouse=True)
def unset(monkeypatch):
    for name in [*_FLAGS, "HEARTH_WEB_RESEARCH_ENABLED", "HEARTH_OLLAMA_BASE_MODEL"]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "qwen4:35b-a3b")


def _offered() -> set[str]:
    return {tool.name for tool in build_hearth_tool_pool() if tool.name.startswith("browser_")}


def test_defaults():
    on = {name for name in _FLAGS if FLAG_REGISTRY[name].default}
    assert on == {f"HEARTH_NB_BROWSER_{part}ENABLED" for part in ("", "ACTIONS_", "QWEN_ENTRY_", "SITE_LINKS_")}
    assert all("HEA-416" in FLAG_REGISTRY[name].default_on_approval for name in on)
    assert nb_browser_enabled() and nb_browser_actions_enabled() and nb_browser_site_links_enabled()
    assert not (
        nb_browser_form_controls_enabled() or nb_browser_signed_in_profile_enabled() or nb_browser_takeover_enabled()
    )
    assert {"browser_open", "browser_fill"} <= _offered()


@pytest.mark.parametrize("value", ["0", "false", "no", "off"])
def test_browser_off_removes_every_browser_tool(monkeypatch, value):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", value)
    assert not (nb_browser_enabled() or nb_browser_actions_enabled() or nb_browser_site_links_enabled())
    assert _offered() == set()


def test_actions_off_keeps_reading(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")
    assert nb_browser_enabled() and not nb_browser_site_links_enabled()
    assert _offered() == {"browser_open", "browser_read", "browser_extract", "browser_find_links"}


def test_web_research_off_keeps_the_browser_off_unless_it_was_turned_on(monkeypatch):
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "false")
    assert not (nb_browser_enabled() or nb_browser_actions_enabled()) and _offered() == set()
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    assert nb_browser_enabled() and nb_browser_actions_enabled()


def test_site_links_default_on_only_for_qwen4(monkeypatch):
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "nanbeige4.3:3b")
    assert nb_browser_actions_enabled() and not nb_browser_site_links_enabled()
    monkeypatch.setenv("HEARTH_NB_BROWSER_SITE_LINKS_ENABLED", "1")
    assert nb_browser_site_links_enabled()


def test_missing_playwright_uses_the_page_reader(monkeypatch):
    class MacOS:
        platform = "darwin"

    monkeypatch.setattr(browser_backend, "sys", MacOS())
    monkeypatch.setitem(__import__("sys").modules, "playwright.async_api", None)
    backend = browser_backend.PlaywrightBrowserBackend()
    assert PAGE_NO_BROWSER in asyncio.run(backend._ensure())
    assert not backend.scripts_ran


def test_hearths_own_notes_are_not_page_text():
    assert visible_char_count(f"{LONG_PAGE_NOTE}\n⠀\n{LONG_PAGE_GAP}") == 0
    assert visible_char_count(f"{LONG_PAGE_NOTE}\n{LONG_PAGE_GAP[:9]}") == 0
    assert visible_char_count(f"\u2800{BROWSER_TRUNCATION_MARKER}") == 0
    assert visible_char_count(f"{LONG_PAGE_NOTE}\n[This is page text]") == 16
