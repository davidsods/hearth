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
        ("//cdn.example.com/a%3Bsid=s384", "//cdn.example.com/a"),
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


@pytest.mark.parametrize(
    ("text", "scrubbed"),
    [
        # Encoded or ";" characters inside userinfo do not end the authority.
        ("//u:p%3Fass@cdn.example/a", "//cdn.example/a"),
        ("//account.name;token=private@attacker.example/a", "//attacker.example/a"),
        # Extra leading slashes. Tab/newline splits inside URLs are a deferred Backlog follow-up.
        ("//u:pa\tss@cdn.example/a", "//cdn.example/a"),  # HEA-407: no longer leaks
        ("///u:p@cdn.example/a", "///cdn.example/a"),
        # Markup brackets and commas inside userinfo.
        ("[//u:p@cdn.example]", "[//cdn.example]"),
        ("[//u:p@[::1]]", "[//[::1]]"),
        ("[//cdn.example/a%3Ftoken=secret384]tail", "[//cdn.example/a]tail"),
        ("//u:p,ass@cdn.example/a", "//cdn.example/a"),
        ("//cdn.example.com/a, //u:p@b.example/c", "//cdn.example.com/a, //b.example/c"),
        # Internationalized, percent-encoded and non-dotted IPv4 hosts.
        ("//u:p@bücher.example/a", "//bücher.example/a"),
        ("//u:p@%65xample.com/a", "//%65xample.com/a"),
        ("//2130706433/a%3Ftoken=secret384", "//2130706433/a"),
        ("//0x7f000001/a%3Ftok384", "//0x7f000001/a"),
        # ";" path params, encoded or without "=".
        ("//cdn.example/a;sid%3Dsecret384", "//cdn.example/a"),
        ("//cdn.example/a;opaque-session-id384", "//cdn.example/a;opaque-session-id384"),
        ("//example.com/a;b", "//example.com/a;b"),
        # "@" with no credentials and an empty host is a path, not a URL.
        ("//@/usr/local/bin", "//@/usr/local/bin"),
    ],
)
def test_codex_review_spellings_are_scrubbed_without_markup_loss(text: str, scrubbed: str) -> None:
    assert sanitize_browser_text(text) == scrubbed


@pytest.mark.parametrize(
    ("text", "scrubbed"),
    [
        ("//alice:secret384@cdn-assets.example/a", "//cdn-assets.example/a"),
        ("//cdn%2eexample/a%3Ftoken=secret384", "//cdn%2eexample/a"),
        ("//alice:secret384@cdn.example:/a", "//cdn.example:/a"),
        ("//alice:secret384@cdn.example/a?token=alpha\tbeta", "//cdn.example/a\tbeta"),
        ("//alice:pa\nss384@cdn.example/a", "//cdn.example/a"),  # HEA-407: no longer leaks
        ("/\t/alice:secret384@cdn.example/a", "//cdn.example/a"),  # HEA-407: no longer leaks
        ("//alice:pa]ss384@cdn.example/a", "//cdn.example/a"),
        ("//alice:pa@ss384@[::1]/a", "//[::1]/a"),
        ("//alice:pa)ss384@cdn.example/a", "//cdn.example/a"),
        ("//cdn.example/a;sid=alpha,beta384", "//cdn.example/a"),
        ("//cdn.example/a%23alpha]beta384", "//cdn.example/a"),
        ("\x60//alice:secret384@cdn.example\x60", "\x60//cdn.example\x60"),
        ("\x60//cdn.example/a%3Ftoken=secret384\x60", "\x60//cdn.example/a\x60"),
        ("[app](//intranet/a%3Ftoken=secret384)", "[app](//intranet/a)"),
        ("[app](//alice@intranet)", "[app](//intranet)"),
        ("//\tuser@domain.com", "//\tuser@domain.com"),
    ],
)
def test_codex_review_round2_spellings(text: str, scrubbed: str) -> None:
    assert sanitize_browser_text(text) == scrubbed


@pytest.mark.parametrize(
    ("text", "scrubbed"),
    [
        # Regressions from the first implementation, fixed per Architecture Option A.
        ("//usr/local/bin\nnotes@home", "//usr/local/bin\nnotes@home"),
        ("[app](//cdn.example/a?token=(x)SECRET384)", "[app](//cdn.example/a)"),
        ("[app](//alice:secret384@a.example)contact@b.example", "[app](//a.example)contact@b.example"),
        (
            'Windows share "//files.example.com/share/report;draft.txt"',
            'Windows share "//files.example.com/share/report;draft.txt"',
        ),
        # High-value leaks fixed per Architecture Option A.
        ("//u:p@[::1]:8443/a%3Ftoken=SECRET384", "//[::1]:8443/a"),
        ("//u:p@host;sid=SECRET384", "//host"),
        ("[app]( //intranet/a%3Ftoken=SECRET384 )", "[app]( //intranet/a )"),
        ("[app](<//intranet/a%3Ftoken=SECRET384>)", "[app](<//intranet/a>)"),
        # Balanced parentheses inside a Markdown destination stay part of the URL text.
        ("[app](//u:p@cdn.example/a(b)c)", "[app](//cdn.example/a(b)c)"),
        ("//cdn.example/report;draft.txt", "//cdn.example/report;draft.txt"),
    ],
)
def test_architecture_option_a_regressions_and_leaks(text: str, scrubbed: str) -> None:
    assert sanitize_browser_text(text) == scrubbed
