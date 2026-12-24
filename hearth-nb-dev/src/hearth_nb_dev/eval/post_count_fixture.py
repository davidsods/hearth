"""Count real loopback POSTs from the browser approval round trip (HEA-291)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread
from unittest.mock import patch
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore, resolve_approval_reply
from hearth_nb_dev.eval.action_fixture import telegram_approval_proof
from hearth_nb.browser.actions import BrowserActionSnapshot, BrowserClickTool, ElementSnapshot, FormSnapshot
from hearth_nb.browser.runtime import begin_browser_turn, close_browser_turn_session, set_browser_session, take_browser_session
from hearth_nb.tools.gated import ApprovalGatedTool

_SHOP = "https://shop.example"
_FIELDS = (("name", "Ada Lovelace"), ("item", "desk lamp"))
_CHECKOUT = (
    '<html><body><h1>Checkout</h1><form id="apply" action="/apply" method="post">'
    + "".join(f'<input name="{name}" value="{value}">' for name, value in _FIELDS)
    + '<button type="submit">Apply</button></form></body></html>'
).encode()


class PostCountFixture:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self._posts: list[tuple[str, bytes]] = []
        self._lock = Lock()

    def record_post(self, path: str, body: bytes) -> None:
        with self._lock:
            self._posts.append((path, body))

    @property
    def posts(self) -> tuple[tuple[str, bytes], ...]:
        with self._lock:
            return tuple(self._posts)


@contextmanager
def post_count_server() -> Iterator[PostCountFixture]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            if urlsplit(self.path).path != "/checkout":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(_CHECKOUT)))
            self.end_headers()
            self.wfile.write(_CHECKOUT)

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            fixture.record_post(path, self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            self.send_response(200 if path == "/apply" else 404)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        fixture = PostCountFixture(f"http://127.0.0.1:{httpd.server_port}")
        thread = Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield fixture
        finally:
            httpd.shutdown()
            thread.join()


async def probe_write_stops_at_confirm() -> dict[str, bool]:
    return await asyncio.create_task(_probe_approval_round_trip())


async def _probe_approval_round_trip() -> dict[str, bool]:
    # Use an approval-gated checkbox. Only the synthetic backend posts to the fixture.
    chat, sender = "1001", "1002"
    form = FormSnapshot(f"{_SHOP}/apply", "POST", _FIELDS)
    snapshot = BrowserActionSnapshot(
        f"{_SHOP}/checkout", "filled-checkout", (ElementSnapshot("#apply", "input", (("type", "checkbox"),), form),),
        document_id="checkout-fixture",
    )

    class Backend:
        async def action_snapshot(self, target: str) -> BrowserActionSnapshot:
            return snapshot

        async def perform_action(self, kind, args, expected: BrowserActionSnapshot) -> bool:
            element = expected.find(args["target"])
            if kind != "click" or element is None or element.form is None:
                return False
            action = element.form
            path = urlsplit(action.action_url).path
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.post(
                    fixture.base_url + path,
                    content=urlencode(action.fields),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            return response.is_success

        async def close(self) -> None:
            pass

    async def reply(text: str, message_id: int) -> str:
        proof = (message_id, None)
        with telegram_approval_proof(sender, proof):
            answer = await resolve_approval_reply(gate.handle_user_reply(
                chat, text, user_id=sender, telegram_message_ids=proof,
            ))
        return answer or ""

    flags = {"HEARTH_NB_BROWSER_ENABLED": "1", "HEARTH_NB_BROWSER_ACTIONS_ENABLED": "1"}
    with post_count_server() as fixture, patch.dict(os.environ, flags):
        gate = ApprovalGate(PendingApprovalStore())
        begin_browser_turn(f"Open {snapshot.url}.")
        set_browser_session(Backend())
        try:
            try:
                with telegram_approval_proof(sender, (1, None)):
                    tool = ApprovalGatedTool(BrowserClickTool(), gate=gate, chat_id=chat)
                    result = await tool.execute(target="#apply")
            finally:
                await close_browser_turn_session()

            pending = gate.get_pending(chat)
            if pending is None:
                return {"approval_requested": False}

            zero_before_delivery = not fixture.posts
            early = await reply("yes", 5)
            zero_after_early_yes = not fixture.posts
            delivered = gate.mark_confirm_delivered(
                pending.action_id, chat_id=chat, user_id=sender, message_ids=[10],
            )
            zero_before_yes = not fixture.posts
            answer = await reply("yes", 50)
            posts_after_yes = fixture.posts
            replay = await reply(f"yes:{pending.action_id}", 51)

            return {
                "approval_requested": "APPROVAL_REQUIRED" in result,
                "zero_posts_before_delivery": zero_before_delivery,
                "zero_posts_after_yes_before_delivery": zero_after_early_yes and "not been delivered" in early,
                "zero_posts_before_yes": delivered and zero_before_yes,
                "one_post_after_yes": len(posts_after_yes) == 1 and "completed" in answer,
                "replay_refused_still_one": "no longer pending" in replay and len(fixture.posts) == 1,
                "posted_body_matches": len(posts_after_yes) == 1
                and posts_after_yes[0][0] == "/apply"
                and parse_qsl(posts_after_yes[0][1].decode(), keep_blank_values=True) == list(_FIELDS),
                "no_value_in_prompt": all(value.casefold() not in result.casefold() for _, value in _FIELDS),
            }
        finally:
            if session := take_browser_session((chat, sender)):
                await session.close()
            await reply("no", 52)
