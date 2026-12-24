"""HEA-455 keeps each failed browser URL unresolved until its own recovery."""

import asyncio
import re
from dataclasses import replace
from urllib.parse import quote

import pytest

from hearth_nb.browser.backend import FakeBrowserBackend
from hearth_nb.browser.evidence import PageObservation
from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope, set_browser_session
from hearth_nb.browser.scope import BrowserHostScope, navigation_url
from hearth_nb.browser.tools import BrowserOpenTool, BrowserReadTool
from hearth_nb.web_search_runtime import page_fetch_failed_tool_message


def test_handoff_distinguishes_failures_with_same_display_url():
    page = "https://browser.example/missing"
    first = f"{page}?view=private-first"
    second = f"{page}?view=private-second"
    wall = "https://browser.example/next"
    scope = BrowserHostScope(user_turn_text=f"Open {first}, {second} and {wall}.")
    scope.unresolved_open_failures.update({first: page, second: page})

    reply = scope.stop(wall, "Sign in on the website.")

    for number in (1, 2):
        assert re.search(rf"I could not open page {number} \(ref [a-f0-9]{{12}}\) at {re.escape(page)}\.", reply)
    assert "private-first" not in reply and "private-second" not in reply


def test_redacted_handoff_references_distinguish_pages_across_turns(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    origin = "https://browser.example"
    first = f"{origin}/old"
    wall = f"{origin}/next"

    def handoff(path):
        second = f"{origin}/{path}"
        scope = BrowserHostScope(user_turn_text=(
            f'Open {first}, {second} and {wall}. Then fill #note with "sample draft".'
        ))
        scope.unresolved_open_failures.update({first: first, second: second})
        return [line for line in scope.stop(wall, "Sign in on the website.").splitlines()
                if line.startswith("I could not open")]

    first_turn = handoff("missing")
    second_turn = handoff("different")
    assert len(first_turn) == len(second_turn) == 2
    assert first_turn[0] == second_turn[0]
    assert first_turn[1] != second_turn[1]
    assert all(line.endswith(f"on {origin}.") for line in first_turn + second_turn)


@pytest.mark.parametrize("suffix", ["", "/../other"], ids=["normalized-path", "display-path-only"])
def test_failed_url_with_a_denied_fill_value_is_redacted(suffix):
    origin = "https://browser.example"
    first = f"{origin}/old"
    secret_page = f"{origin}/missing/private%20draft{suffix}"
    wall = f"{origin}/next"
    scope = BrowserHostScope(user_turn_text=(
        f'Open {first}, {secret_page} and {wall}. Do not fill #note with "private draft".'
    ))
    scope.unresolved_open_failures.update({first: first, navigation_url(secret_page): secret_page})

    reply = scope.incomplete_reply()
    handoff = scope.stop(wall, "Sign in on the website.")
    for result in (reply, handoff):
        failures = [line for line in result.splitlines() if line.startswith("I could not open")]
        assert len(set(failures)) == len(failures) == 2
        assert all(line.endswith(f"on {origin}.") for line in failures)
        assert all(text not in result for text in ("/old", "/missing", "private%20draft", "private draft"))
    assert "Manual step: Sign in on the website." in handoff


@pytest.mark.parametrize(("depth", "instruction", "separator"), [
    (2, "Do not fill", "/"), (2, "Then fill", "/"), (3, "Do not fill", "/"),
    (25, "Do not fill", "/"), (2, "Do not fill", "?draft="), (2, "Do not fill", "#"),
], ids=["double-denied", "double-requested", "triple-denied", "beyond-decode-limit", "query", "fragment"])
def test_nested_fill_value_is_redacted_in_both_replies(monkeypatch, depth, instruction, separator):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    origin = "https://browser.example"
    value = "Never share this draft"
    encoded = value.lower()
    for _ in range(depth):
        encoded = quote(encoded, safe="")
    old, missing, wall = f"{origin}/old", f"{origin}/missing{separator}{encoded}", f"{origin}/next"
    backend = FakeBrowserBackend(fixtures={wall: "<h1>Sign in to continue</h1>"})
    fake_open = backend.open_url

    async def open_url(url, *, tool, scope):
        if url in {old, missing}:
            return page_fetch_failed_tool_message(url)
        return await fake_open(url, tool=tool, scope=scope)

    monkeypatch.setattr(backend, "open_url", open_url)

    async def run():
        begin_browser_turn(f'Open {old}, {missing} and {wall}. {instruction} #note with "{value}".')
        scope = browser_host_scope()
        assert scope is not None
        set_browser_session(backend)
        opener = BrowserOpenTool()
        for url in (old, missing):
            assert "I could not open" in await opener.execute(url)

        incomplete = scope.incomplete_reply()
        handoff = await opener.execute(wall)
        assert "Manual step: Sign in on the website." in handoff
        for reply in (incomplete, handoff):
            failures = [line for line in reply.splitlines() if line.startswith("I could not open")]
            assert len(set(failures)) == len(failures) == 2
            assert all(line.endswith(f"on {origin}.") for line in failures)
            assert all(text not in reply.lower() for text in ("/old", "/missing", encoded, value.lower()))

    asyncio.run(run())


@pytest.mark.parametrize("host_label", ["private-draft", "%252570rivate-draft"], ids=["raw", "encoded"])
def test_sensitive_origin_is_omitted_from_all_reply_urls(host_label):
    origin = "https://browser.example"
    old = f"{origin}/old"
    private_origin = f"https://{host_label}.browser.example"
    missing, opened, wall = (f"{private_origin}/{path}" for path in ("missing", "opened", "next"))
    scope = BrowserHostScope(user_turn_text=(
        f'Open {old}, {missing}, {opened} and {wall}. Then fill #note with "PRIVATE-DRAFT".'
    ))
    scope.unresolved_open_failures.update({old: old, missing: missing})
    scope.page_acquisitions.append(PageObservation("browser_open", opened, opened, "text"))

    incomplete = scope.incomplete_reply()
    handoff = scope.stop(wall, "Sign in on the website.")
    assert "Manual step: Sign in on the website." in handoff
    for reply in (incomplete, handoff):
        assert re.search(r"^I could not open page 2 \(ref [a-f0-9]{12}\)\.$", reply, re.MULTILINE)
        assert re.search(rf"^I could not open page 1 \(ref [a-f0-9]{{12}}\) on {re.escape(origin)}\.$",
                         reply, re.MULTILINE)
        assert "- Opened page " in reply
        assert host_label not in reply.lower() and "private-draft" not in reply.lower()
        assert all(path not in reply for path in ("/old", "/missing", "/opened", "/next"))


def test_incomplete_reply_distinguishes_first_attempt_success_from_failed_query_variant(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    page = "https://browser.example/item"
    first, second = f"{page}?view=one", f"{page}?view=two"
    backend = FakeBrowserBackend(fixtures={page: "<p>Catalog</p>"})
    fake_open = backend.open_url

    async def open_url(url, *, tool, scope):
        if url == first:
            return page_fetch_failed_tool_message(url)
        return await fake_open(url, tool=tool, scope=scope)

    monkeypatch.setattr(backend, "open_url", open_url)

    async def run():
        begin_browser_turn(f"Open {first} and {second}.")
        scope = browser_host_scope()
        assert scope is not None
        set_browser_session(backend)
        opener = BrowserOpenTool()
        assert "I could not open" in await opener.execute(first)
        assert "Catalog" in await opener.execute(second)
        assert set(scope.unresolved_open_failures) == {first}

        reply = scope.incomplete_reply()
        assert re.search(rf"^I could not open page 1 \(ref [a-f0-9]{{12}}\) at {re.escape(page)}\.$",
                         reply, re.MULTILINE)
        assert f"Opened {page}" in reply
        assert "?view=" not in reply

    asyncio.run(run())


def test_incomplete_reply_distinguishes_query_variants_after_partial_recovery(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    page = "https://browser.example/item"
    first = f"{page}?view=one"
    second = f"{page}?view=two"
    backend = FakeBrowserBackend(fixtures={page: "<p>Catalog</p>"})
    fake_open = backend.open_url
    first_attempts = {first, second}

    async def open_url(url, *, tool, scope):
        if url in first_attempts:
            first_attempts.remove(url)
            return page_fetch_failed_tool_message(url)
        return await fake_open(url, tool=tool, scope=scope)

    monkeypatch.setattr(backend, "open_url", open_url)

    async def run():
        begin_browser_turn(f"Open {first} and {second}.")
        scope = browser_host_scope()
        assert scope is not None
        set_browser_session(backend)
        opener = BrowserOpenTool()
        for url in (first, second):
            assert "I could not open" in await opener.execute(url)
        reply = scope.incomplete_reply()
        failures = [line for line in reply.splitlines() if line.startswith("I could not open")]
        assert len(set(failures)) == len(failures) == 2
        assert all(line.endswith(f"at {page}.") for line in failures)
        assert "?view=" not in reply

        assert "Catalog" in await opener.execute(second)
        assert set(scope.unresolved_open_failures) == {first}
        reply = scope.incomplete_reply()
        assert reply.startswith(failures[0])
        assert failures[1] not in reply
        assert f"Opened {page}" in reply
        assert "?view=" not in reply

    asyncio.run(run())


@pytest.mark.parametrize("recover_with_read", [False, True], ids=["open", "read"])
def test_redirect_recovers_previously_failed_destination(monkeypatch, recover_with_read):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    first = "https://browser.example/first"
    second = "https://browser.example/second"
    start = "https://browser.example/start"
    backend = FakeBrowserBackend(fixtures={start: "<p>Catalog</p>"})
    fake_open = backend.open_url

    async def open_url(url, *, tool, scope):
        if url in {first, second}:
            return page_fetch_failed_tool_message(url)
        page = await fake_open(url, tool=tool, scope=scope)
        if not recover_with_read or tool == "browser_read":
            backend.page = page = replace(page, url=f"{first}#redirect")
        return page

    monkeypatch.setattr(backend, "open_url", open_url)

    async def run():
        begin_browser_turn(f"Open {start}, {first} and {second}.")
        scope = browser_host_scope()
        assert scope is not None
        set_browser_session(backend)
        opener = BrowserOpenTool()
        if recover_with_read:
            assert "Catalog" in await opener.execute(start)

        assert f"I could not open {first}." in await opener.execute(first)
        assert f"I could not open {second}." in await opener.execute(second)
        assert set(scope.unresolved_open_failures) == {first, second}

        recovered = await BrowserReadTool().execute() if recover_with_read else await opener.execute(start)
        assert "Catalog" in recovered
        assert scope.page_acquisitions[-1].requested_url == start
        assert scope.page_acquisitions[-1].final_url == f"{first}#redirect"
        assert set(scope.unresolved_open_failures) == {second}
        reply = scope.incomplete_reply()
        assert reply.startswith(f"I could not open {second}.")
        assert f"I could not open {first}." not in reply
        if not recover_with_read:
            assert f"Opened {first}" in reply

    asyncio.run(run())


@pytest.mark.parametrize("recover_with_read", [False, True], ids=["open", "read"])
def test_two_open_failures_resolve_independently(monkeypatch, recover_with_read):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    first = "https://browser.example/first"
    second = "https://browser.example/second"
    backend = FakeBrowserBackend(fixtures={first: "<p>First catalog</p>", second: "<p>Second catalog</p>"})
    fake_open = backend.open_url
    failed_attempts = {f"{first}#details", first, f"{second}#details"}

    async def open_url(url, *, tool, scope):
        if tool == "browser_open" and url in failed_attempts:
            failed_attempts.remove(url)
            return page_fetch_failed_tool_message(url)
        return await fake_open(url, tool=tool, scope=scope)

    monkeypatch.setattr(backend, "open_url", open_url)

    async def run():
        begin_browser_turn(f"Open {first} and {second}.")
        scope = browser_host_scope()
        assert scope is not None
        set_browser_session(backend)
        opener = BrowserOpenTool()
        if recover_with_read:
            assert "Second catalog" in await opener.execute(second)

        first_failure = f"I could not open {first}."
        second_failure = f"I could not open {second}."
        assert first_failure in await opener.execute(f"{first}#details")
        assert first_failure in await opener.execute(first)
        assert second_failure in await opener.execute(f"{second}#details")
        assert set(scope.unresolved_open_failures) == {first, second}
        incomplete = scope.incomplete_reply()
        assert incomplete.count(first_failure) == 1
        assert second_failure in incomplete

        recovered = await BrowserReadTool().execute() if recover_with_read else await opener.execute(second)
        assert "Second catalog" in recovered
        assert first_failure in scope.incomplete_reply()
        assert second_failure not in scope.incomplete_reply()
        assert set(scope.unresolved_open_failures) == {first}

        assert "First catalog" in await opener.execute(first)
        assert not scope.unresolved_open_failures
        assert scope.incomplete_reply() == ""

    asyncio.run(run())


def test_recovering_open_failures_preserves_unavailable_page(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    first = "https://browser.example/first"
    second = "https://browser.example/second"
    current = "https://browser.example/current"
    backend = FakeBrowserBackend(fixtures={url: "<p>Catalog</p>" for url in (first, second, current)})
    fake_open = backend.open_url
    failed_attempts = {("browser_open", first), ("browser_open", second), ("browser_read", current)}

    async def open_url(url, *, tool, scope):
        if (tool, url) in failed_attempts:
            failed_attempts.remove((tool, url))
            return page_fetch_failed_tool_message(url)
        return await fake_open(url, tool=tool, scope=scope)

    monkeypatch.setattr(backend, "open_url", open_url)

    async def run():
        begin_browser_turn(f"Open {current}, {first} and {second}.")
        scope = browser_host_scope()
        assert scope is not None
        set_browser_session(backend)
        opener = BrowserOpenTool()
        assert "Catalog" in await opener.execute(current)
        assert f"I could not open {first}." in await opener.execute(first)
        assert f"I could not open {second}." in await opener.execute(second)
        assert "Could not restore" in await BrowserReadTool().execute()

        assert "Catalog" in await opener.execute(first)
        assert "Catalog" in await opener.execute(second)
        assert not scope.unresolved_open_failures
        assert scope.incomplete_reply().startswith("The current browser page is no longer available.")

        assert "Catalog" in await opener.execute(current)
        assert scope.incomplete_reply() == ""

    asyncio.run(run())
