"""HEA-642: a robot check, or a page that shows nothing but its title, isn't passed on as the page's content."""

import pytest

from hearth_nb.browser.handoff import is_bot_check
from hearth_nb.browser.page_scripts import NOT_LOADED_NOTE, missing_content_note
from test_hea607_page_scripts import _PAGES, _chat, chromium, site  # noqa: F401

_CHECK = (
    "JavaScript is disabled\nIn order to continue, we need to verify that you're not a robot. "
    "This requires JavaScript. Enable JavaScript and then reload the page."
)
_ARTICLE = "How sign-up forms work. " + "Some sites ask you to confirm you're not a robot before they let you in. " * 12


@pytest.mark.parametrize("text", [
    _CHECK, "Please confirm you are not a robot.", "Prove you’re not a bot to continue", "Verify you are human",
])
def test_a_short_page_that_asks_for_a_check_is_recognized(text):
    assert is_bot_check(text)


@pytest.mark.parametrize("text", [_ARTICLE, "Our robot vacuum is not a toy.", "Check that you are not at the wrong gate."])
def test_other_pages_are_still_read(text):
    assert not is_bot_check(text)


def test_only_a_page_that_shows_nothing_but_its_title_gets_the_note():
    html = "<title>Threads</title><script></script>"
    assert missing_content_note(html, " Threads\n", scripts_ran=True, title="Threads") == NOT_LOADED_NOTE
    assert not missing_content_note(html, "Threads\nFirst post", scripts_ran=True, title="Threads")
    assert not missing_content_note("<title>Threads</title>", "Threads", scripts_ran=True, title="Threads")


def test_real_browser(site, monkeypatch):  # noqa: F811
    monkeypatch.setitem(_PAGES, "/robot", f"<title>Books</title><p>{_CHECK}</p><script></script>")
    monkeypatch.setitem(_PAGES, "/empty", "<title>Threads</title><div id=app></div><script></script>")
    stopped = _chat(site, "/robot", "Open PAGE and tell me what it says")
    assert "CAPTCHA" in stopped and "JavaScript is disabled" not in stopped
    assert NOT_LOADED_NOTE in _chat(site, "/empty", "Open PAGE and tell me what it says")
