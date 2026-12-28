"""HEA-639: an empty link listing no longer replaces the answer to a question that wasn't about links."""

import pytest

from test_hea335_zero_links_followups import _browser_turn, _verify

_URL = "https://lamps.example/lamp"
_HTML = "<title>Alder Lamp</title><h1>Alder Lamp</h1><p>An oak desk lamp. It costs $48.</p>"
_NO_LINKS = "There are no links on this page."
_NOT_THERE = "I couldn't find that on this page."
_WARRANTY = f"Open {_URL} in your browser and tell me how long the warranty is."
_PRICE = f"Open {_URL} in your browser and tell me what the lamp costs."


def verify(monkeypatch, prompt, reply):
    turn = _browser_turn(monkeypatch, prompt, [("browser_open", _URL), "browser_find_links"], fixtures={_URL: _HTML})
    return _verify(prompt, reply, turn)


@pytest.mark.parametrize("prompt, reply", [
    (_WARRANTY, "The page doesn't say how long the warranty is."),
    (_WARRANTY, "The page does not mention a warranty, and there are no links to follow."),
    (_WARRANTY, "I couldn't find any warranty information on the page. It says the Alder Lamp costs $48."),
    (_PRICE, "The Alder Lamp costs $48."),
])
def test_the_answer_is_kept(monkeypatch, prompt, reply):
    assert verify(monkeypatch, prompt, reply) == reply


@pytest.mark.parametrize("prompt, reply", [
    (_WARRANTY, "The warranty is 5 years."),
    (_WARRANTY, "The Alder Lamp has a two year warranty."),
    (_WARRANTY, "The Alder Lamp comes with a lifetime warranty."),
    (_WARRANTY, "The page doesn't say, but it is usually 2 years."),
    (_WARRANTY, "The page doesn't say. See https://lamps.example/warranty for details."),
    (_WARRANTY, "The page doesn't say. Follow the warranty link for details."),
    (_PRICE, "The Alder Lamp costs $52."),
])
def test_an_invented_answer_or_link_is_still_corrected(monkeypatch, prompt, reply):
    assert verify(monkeypatch, prompt, reply) == _NOT_THERE


def test_a_question_about_links_keeps_the_no_links_reply(monkeypatch):
    prompt = f"Open {_URL} in your browser and tell me what links are on it."
    assert verify(monkeypatch, prompt, "The page doesn't list its warranty.") == _NO_LINKS
