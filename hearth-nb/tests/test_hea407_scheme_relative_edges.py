"""HEA-407: exotic scheme-relative URL edge cases left from HEA-384 (credentials must not survive)."""

from __future__ import annotations

import time

import pytest

from hearth_nb.browser.content import sanitize_browser_text


@pytest.mark.parametrize(
    ("text", "scrubbed"),
    [
        # A line split inside the host keeps the password out.
        ("see //alice:SECRET@cdn.\nexample/a end", "see //cdn.\nexample/a end"),
        # Browsers drop tabs/newlines inside a URL, so "/<tab>/host" is a scheme-relative start.
        ("see /\t/cdn.example/a%3Ftoken=SECRET end", "see //cdn.example/a end"),
        ("see /\n/cdn.example/a?token=SECRET end", "see //cdn.example/a end"),
        # A line split inside the password.
        ("see //alice:pa\nss@cdn.example/a end", "see //cdn.example/a end"),
        # Comma straight after the host.
        ("see //alice:SECRET@cdn.example, next", "see //cdn.example, next"),
        # Quotes inside the password.
        ("see //alice:sec'ret@cdn.example/a end", "see //cdn.example/a end"),
        ('see //alice:sec"ret@cdn.example/a end', "see //cdn.example/a end"),
        # Ideographic full stop and trailing-dot hosts keep working.
        ("see //cdn.example。/a?token=SECRET end", "see //cdn.example。/a end"),
        ("see //cdn.example./a?token=SECRET end", "see //cdn.example./a end"),
    ],
)
def test_exotic_scheme_relative_urls_are_scrubbed(text: str, scrubbed: str) -> None:
    out = sanitize_browser_text(text)
    assert out == scrubbed
    assert "SECRET" not in out and "sec'ret" not in out and 'sec"ret' not in out


@pytest.mark.parametrize(
    "text",
    [
        "// a comment: not a url",
        "path/to//file:name@2x.png",
        "see /\t/ a tab-separated comment",
        "ratio 3//4 and a:b@c",
    ],
)
def test_ordinary_text_is_left_alone(text: str) -> None:
    assert sanitize_browser_text(text) == text


def test_userinfo_scan_stays_linear() -> None:
    nasty = "//" + ":".join(["a"] * 20000) + " end"
    start = time.perf_counter()
    sanitize_browser_text(nasty * 5)
    assert time.perf_counter() - start < 5
