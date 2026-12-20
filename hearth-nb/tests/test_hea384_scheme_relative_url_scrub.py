"""HEA-384: scheme-relative //... URLs in browser page text."""

from __future__ import annotations

import pytest

from hearth_nb.browser.content import sanitize_browser_text, wrap_browser_page_for_tool


@pytest.mark.parametrize(
    ("text", "scrubbed"),
    [
        # Userinfo on domain, single-label, IPv4, IPv6 and port hosts.
        ("see //user:pass@host/x here", "see //host/x here"),
        ("//user:pass@host/...", "//host/..."),
        ("//user@cdn.example.com/app.js", "//cdn.example.com/app.js"),
        ("//user:p@ss@host/x", "//host/x"),
        ("x //user@1.2.3.4:80/a", "x //1.2.3.4:80/a"),
        ("//u:p@192.168.0.1:8080/a", "//192.168.0.1:8080/a"),
        ("//u:p@[2001:db8::1]:8443/a", "//[2001:db8::1]:8443/a"),
        ("//u:p@[::1]/a", "//[::1]/a"),
        ("//u:p@localhost:3000/a", "//localhost:3000/a"),
        ("//u:p@intranet:8080/a", "//intranet:8080/a"),
        ("//u:p@host", "//host"),
        # Encoded query/fragment suffixes and ";" params.
        ("//account:private@docs.example/path%3Ftoken=opaque", "//docs.example/path"),
        ("//localhost:3000/a%23tok384", "//localhost:3000/a"),
        ("//intranet:8080/a%3ftoken=q384", "//intranet:8080/a"),
        ("//[2001:db8::1]/p%23frag384", "//[2001:db8::1]/p"),
        ("//example.com./a%3Fx384", "//example.com./a"),
        ("see //cdn.example.com/a;jsessionid=SECRET384", "see //cdn.example.com/a"),
        ("//cdn.example.com/a%3Bsid=s384", "//cdn.example.com/a%3Bsid=s384"),
        # Query and fragment secrets (also covered by the HEA-346 scrub).
        (
            "//cdn.example.com/app.js?token=secret384#access_token=abc384",
            "//cdn.example.com/app.js",
        ),
        ("//[::1]/a?token=z384", "//[::1]/a"),
        # Markdown and punctuation boundaries.
        ("(//user:pass@cdn.example.com/x)", "(//cdn.example.com/x)"),
        ("[link](//u:p@cdn.example.com/a)", "[link](//cdn.example.com/a)"),
        ("[see //u:p@cdn.example.com/a]", "[see //cdn.example.com/a]"),
        ("<//u@h.example/a>", "<//h.example/a>"),
        ("//u:p@host/x, next", "//host/x, next"),
        ('"//u:p@host/x"', '"//host/x"'),
        ("a=//u:p@host/x", "a=//host/x"),
        # Empty host after userinfo: drop rather than show a path segment as the host.
        ("go //u@/actual.example now", "go  now"),
    ],
)
def test_scheme_relative_urls_lose_userinfo_and_secret_suffixes(text: str, scrubbed: str) -> None:
    assert sanitize_browser_text(text) == scrubbed


@pytest.mark.parametrize(
    "text",
    [
        # Code comments.
        "// user@domain.com",
        "// https://x.example/a",
        "// TODO: ask user@domain.com",
        "//see notes@home later",
        "//foo@bar baz",
        # File paths, UNC shares and double-slash paths.
        "foo//bar",
        "//usr/local/bin",
        "//usr/local/bin/tool@v2",
        "//server/share",
        "//server/share/file.txt",
        "C://temp//file",
        "a.//b@c.d",
        "path//to//user@thing",
        # Ordinary URLs and prose are unchanged by the scheme-relative pass.
        "https://x.example//y",
        "https://example.com/@handle/post",
        "[see //cdn.example.com/a]",
        "//example.com/a;b",
        "Ready? Click Continue",
        "Use // for comments and a/b for paths",
    ],
)
def test_comments_paths_and_prose_are_not_corrupted(text: str) -> None:
    assert sanitize_browser_text(text) == text


def test_comment_query_text_keeps_the_hea346_scrub() -> None:
    # HEA-346 scrubs "?..." through the token; HEA-384 does not loosen that.
    assert sanitize_browser_text("// TODO: check foo?bar") == "// TODO: check foo"


def test_scheme_urls_still_lose_userinfo_next_to_scheme_relative_ones() -> None:
    text = "https://u:p@x.example//y and //u2:p2@y.example/z"
    assert sanitize_browser_text(text) == "https://x.example//y and //y.example/z"


def test_wrapped_page_hides_scheme_relative_secrets() -> None:
    wrapped = wrap_browser_page_for_tool(
        "https://example.com/",
        "Get //hea384u:hea384p@cdn.example/a and //cdn.example/b%3Ftoken=hea384q. // TODO: keep me",
    )
    assert "//cdn.example/a" in wrapped and "//cdn.example/b" in wrapped
    assert "// TODO: keep me" in wrapped
    assert "hea384" not in wrapped
