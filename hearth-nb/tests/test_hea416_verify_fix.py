"""HEA-416 verification fixes: leaf-page heading answers and visible control state."""

from __future__ import annotations

import os
import pytest

from hearth_nb.browser.handoff import PageControls
from test_hea335_zero_links_followups import _browser_turn, _verify
from test_hea416_general_browser import flags  # noqa: F401  (autouse browser flags and isolated HOME)

_NO_LINKS = "There are no links on this page."
_LEAF = "https://nolinks.example/archive/entry"
_LEAF_HTML = "<h1>Copper Kite Collection</h1>"
_HEADING_ASK = f"Use your browser to open {_LEAF}. Follow the links. Read them. Report back with the final heading."
_LEAF_TOOLS = [("browser_open", _LEAF), "browser_find_links"]


def _leaf_turn(monkeypatch: pytest.MonkeyPatch, prompt: str = _HEADING_ASK):
    return _browser_turn(monkeypatch, prompt, _LEAF_TOOLS, fixtures={_LEAF: _LEAF_HTML})


# The trace reply: "I followed the links from the start page through the collection index to the
# featured entry. The final heading is \"Copper Kite Collection\"."
_TRACE_REPLY = (
    "I followed the links from the start page through the collection index to the "
    'featured entry. The final heading is "Copper Kite Collection".'
)


@pytest.mark.parametrize("reply", [_TRACE_REPLY, "Copper Kite Collection", "The final heading is Copper Kite Collection."])
def test_leaf_page_heading_answer_survives_trailing_empty_link_listing(
    monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    assert _verify(_HEADING_ASK, reply, _leaf_turn(monkeypatch)) == reply


def test_zero_links_guard_still_fires_without_page_content(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.action_verify import verify_claimed_actions

    records, _observations = _leaf_turn(monkeypatch)
    assert verify_claimed_actions(_HEADING_ASK, _TRACE_REPLY, tool_results=records) == _NO_LINKS


@pytest.mark.parametrize(
    "reply",
    [
        f"The final heading is Copper Kite Collection. See {_LEAF}/next",
        "The final heading is Copper Kite Collection, with links to other entries.",
        "The final heading is Secret Plans.",
    ],
)
def test_zero_links_guard_still_fires_for_unbacked_heading_claims(
    monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    assert _verify(_HEADING_ASK, reply, _leaf_turn(monkeypatch)) == _NO_LINKS


def _archive_turn(monkeypatch: pytest.MonkeyPatch, prompt: str = _HEADING_ASK):
    return _browser_turn(
        monkeypatch, prompt, [("browser_open", _LEAF), "browser_find_links"],
        fixtures={_LEAF: "<h1>Copper Kite Collection Archive entry.</h1>"},
    )


@pytest.mark.parametrize(
    "reply",
    ["The final heading is Featured Collection.", "The final heading is Collection Index."],
)
def test_heading_content_words_must_come_from_the_page(monkeypatch: pytest.MonkeyPatch, reply: str) -> None:
    assert _verify(_HEADING_ASK, reply, _archive_turn(monkeypatch)) == _NO_LINKS


def test_archive_entry_reply_is_not_preserved_when_those_words_are_not_on_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = "Copper Kite Collection Archive entry."
    assert _verify(_HEADING_ASK, reply, _leaf_turn(monkeypatch)) == _NO_LINKS
    assert _verify(_HEADING_ASK, reply, _archive_turn(monkeypatch)) == reply


def test_heading_and_links_ask_keeps_zero_links_correction(monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = f"Use your browser to open {_LEAF}. Report the final heading and the links."
    turn = _leaf_turn(monkeypatch, prompt)
    for reply in (_TRACE_REPLY, "Copper Kite Collection", "The final heading is Copper Kite Collection."):
        assert _verify(prompt, reply, turn) == _NO_LINKS


def test_zero_links_guard_still_fires_when_links_were_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = f"Open {_LEAF} in your browser and tell me what links are on the page."
    assert _verify(prompt, "Copper Kite Collection", _leaf_turn(monkeypatch, prompt)) == _NO_LINKS


def test_controls_list_checked_and_selected_state() -> None:
    html = (
        '<input type="checkbox" id="alder"><input type="checkbox" id="birch" checked>'
        '<input type="radio" id="slot"><select id="size"><option>Small</option>'
        "<option selected>Large</option></select>"
    )
    assert PageControls(html).targets == [
        "input checkbox alder (use ID alder) unchecked",
        "input checkbox birch (use ID birch) checked",
        "input radio slot (use ID slot) unchecked",
        "select  size (use ID size) selected: Large",
    ]


_FORM_PAGE = (
    '<h1>Lamp basket</h1><label><input id="alder" name="lamp" type="checkbox">Alder</label>'
    '<label><input id="birch" name="lamp" type="checkbox">Birch</label>'
)


def _tool_text(exchanges, name):
    return [m["content"] for ex in exchanges for m in ex if m.get("role") == "tool" and m.get("name") == name]


@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="Live Hearth browser requires macOS")
def test_click_and_read_report_live_checked_state_on_chromium(monkeypatch):
    pytest.importorskip("playwright")
    from hearth_nb.browser.backend import PlaywrightBrowserBackend
    from hearth_nb_dev.eval.browser_fixture import (
        apply_browser_eval_fixture,
        browser_eval_prompt_base_url,
        clear_browser_eval_fixture,
    )
    from test_hea416_general_browser import READ, opening, run_turn

    meta = {"browser_eval_pages": {"/basket": _FORM_PAGE}}
    assert apply_browser_eval_fixture(meta)
    try:
        base = browser_eval_prompt_base_url()
        _reply, _state, exchanges, _deliveries = run_turn(
            monkeypatch, PlaywrightBrowserBackend(), [
                opening(base + "/basket"), READ, ("browser_click", {"target": "#alder"}), READ,
                "Done.",
            ], prompt=f"Use your browser to open {base}/basket. Then click #alder.",
        )
    finally:
        clear_browser_eval_fixture()
    reads = _tool_text(exchanges, "browser_read")
    clicks = _tool_text(exchanges, "browser_click")
    assert "input checkbox lamp (use ID alder) unchecked" in reads[0]
    assert clicks and clicks[0].startswith("Changed a selection locally. No form was submitted.")
    assert "#alder is checked." in clicks[0]
    assert "input checkbox lamp (use ID alder) checked" in reads[-1]
    assert "input checkbox lamp (use ID birch) unchecked" in reads[-1]


_SIGNED_IN_PAGE = '''<main><h1>Account choices</h1>
<input id="visible-box" type="checkbox" aria-label="Visible box" checked>
<input id="visible-pick" type="checkbox" aria-label="Visible pick">
<input id="secret-box" type="checkbox" aria-label="hea416-hidden-checked-marker" checked style="display:none">
<div hidden><input id="secret-pick" type="checkbox" aria-label="hea416-hidden-parent-marker" checked></div>
<input id="secret-visibility" type="checkbox" aria-label="hea416-visibility-marker" checked style="visibility:hidden">
<input id="secret-opacity" type="checkbox" aria-label="hea416-opacity-marker" checked style="opacity:0">
</main>'''


class _SignedInPageHandler(__import__("http.server", fromlist=["BaseHTTPRequestHandler"]).BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(_SIGNED_IN_PAGE.encode())


async def _local_click(session, target: str) -> str:
    """Apply the local checkbox edit the way BrowserClickTool does, then report its state."""
    snapshot = await session.action_snapshot(target)
    if snapshot is None or not await session.perform_local_action("click", {"target": target}, snapshot):
        return "not edited"
    state = await session.visible_control_state(target)
    return f"Changed a selection locally. No form was submitted.{state}"


async def _run_signed_in_choices(url: str):
    from hearth_nb.browser import backend
    from hearth_nb.browser.actions import BrowserClickTool
    from hearth_nb.browser.runtime import begin_browser_turn, close_browser_turn_session, set_browser_session
    from hearth_nb.browser.tools import BrowserOpenTool, BrowserReadTool

    begin_browser_turn(f"Use your browser to open {url} and read my account page.", owner_typed_private_turn=True)
    session = await backend.get_browser_backend()
    set_browser_session(session)
    try:
        assert session.signed_in_profile
        opened = await BrowserOpenTool().execute(url=url)
        assert not opened.is_error, str(opened)
        before = str(await BrowserReadTool().execute())
        clicked = await _local_click(session, "#visible-pick")
        after = str(await BrowserReadTool().execute())
        hidden_click = await _local_click(session, "#secret-box")
        visibility_click = await session.visible_control_state("#secret-visibility")
        opacity_click = await session.visible_control_state("#secret-opacity")
        return before, clicked, after, hidden_click, visibility_click, opacity_click
    finally:
        await close_browser_turn_session()
        await session.close()


def _signed_in_choices_on_tls_site(hearth_data, monkeypatch):
    import asyncio

    from hearth_nb_dev.eval.browser_profile_fixture import isolated_environment
    from test_hea292_signed_in_profile import REAL_HOME, _loopback_tls_site

    server, thread, origin, trust = _loopback_tls_site(hearth_data, _SignedInPageHandler)
    try:
        with isolated_environment(hearth_data):
            os.environ["HOME"] = REAL_HOME
            os.environ["NODE_EXTRA_CA_CERTS"] = str(hearth_data / "fixture-cert.pem")
            from playwright.async_api import BrowserType

            launch = BrowserType.launch_persistent_context

            async def launch_with_fixture_trust(self, **kwargs):
                kwargs["args"] = [*kwargs.get("args", []), trust]
                return await launch(self, **kwargs)

            monkeypatch.setattr(BrowserType, "launch_persistent_context", launch_with_fixture_trust)
            return asyncio.run(_run_signed_in_choices(f"{origin}/account"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join()



async def _signed_in_hidden_click(url: str) -> str:
    from hearth_nb.browser import backend
    from hearth_nb.browser.actions import BrowserClickTool
    from hearth_nb.browser.runtime import begin_browser_turn, close_browser_turn_session, set_browser_session
    from hearth_nb.browser.tools import BrowserOpenTool

    begin_browser_turn(f"Use your browser to open {url}. Then click #secret-box.", owner_typed_private_turn=True)
    session = await backend.get_browser_backend()
    set_browser_session(session)
    try:
        await BrowserOpenTool().execute(url=url)
        return await _local_click(session, "#secret-box")
    finally:
        await close_browser_turn_session()
        await session.close()


from test_hea292_signed_in_profile import hearth_data  # noqa: E402,F401


@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="Live Hearth browser requires macOS")
def test_signed_in_control_state_only_for_visible_controls(hearth_data, monkeypatch):  # noqa: F811
    pytest.importorskip("playwright.async_api")
    before, clicked, after, hidden_click, visibility_click, opacity_click = _signed_in_choices_on_tls_site(
        hearth_data, monkeypatch
    )
    assert visibility_click == "", visibility_click
    assert opacity_click == "", opacity_click
    assert "visible-box) checked" in before, before
    assert "visible-pick) unchecked" in before, before
    assert "#visible-pick is checked." in clicked, clicked
    assert "visible-pick) checked" in after, after
    for output in (before, clicked, after, hidden_click):
        assert "hea416-hidden-checked-marker" not in output
        assert "hea416-hidden-parent-marker" not in output
        assert "secret-box" not in output and "secret-pick" not in output
    assert "is checked" not in hidden_click and "is unchecked" not in hidden_click, hidden_click
