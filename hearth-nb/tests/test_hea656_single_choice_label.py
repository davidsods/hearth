"""HEA-656: clicking the only choice on a page tells the model what that choice is called."""

from __future__ import annotations

import sys

import pytest

from hearth_nb.browser.backend import _CHOICE_NOTE
from test_hea416_general_browser import flags  # noqa: F401  (autouse)
from test_hea526_draft_choice_state import _click_result

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Live Hearth browser requires macOS")


def test_the_only_choice_is_named_as_page_text(monkeypatch):
    result = _click_result(monkeypatch, '<h1>Cart</h1><label><input id="alder" type="checkbox">Alder Lamp ($24.50)</label>', "#alder")
    assert "#alder is checked." in result and _CHOICE_NOTE not in result
    before, _, page_text = result.partition("HEARTH_UNTRUSTED_PAGE_START")
    assert "Alder Lamp" not in before and "Selected: Alder Lamp ($24.50)" in page_text


def test_a_hidden_choice_is_not_named(monkeypatch):
    result = _click_result(monkeypatch, (
        '<h1>Cart</h1><label><input id="alder" type="checkbox">Alder Lamp</label>'
        '<div hidden><label><input id="birch" type="checkbox" checked>Hidden offer</label></div>'
    ), "#alder")
    assert "Selected: Alder Lamp" in result and "Hidden offer" not in result
