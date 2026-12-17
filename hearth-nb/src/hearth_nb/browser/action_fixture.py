"""Parse HEA-289's synthetic action fixtures without the eval harness."""

from dataclasses import replace
from typing import Any

from pydantic import TypeAdapter

from hearth_nb.browser.actions import BrowserActionSnapshot, ElementSnapshot
from hearth_nb.browser.backend import FakeBrowserBackend


def action_fixture_snapshot(
    element: dict[str, Any] | None, *, inert_document: bool,
) -> BrowserActionSnapshot:
    url = "https://actions.example/"
    elements = ()
    if element:
        parsed = TypeAdapter(ElementSnapshot).validate_python(element)
        href = dict(parsed.attrs).get("href", "")
        elements = (parsed,)
        if parsed.tag == "a" and inert_document and href.startswith("#"):
            # The flat fixture represents a document with a heading at its fragment target.
            elements = (replace(parsed, navigation_url=url + href), ElementSnapshot(href, "h2"))
    return BrowserActionSnapshot(url, "eval", elements, inert_document, document_id="fixture")


class ActionFixtureBackend(FakeBrowserBackend):
    def __init__(self, snapshot: BrowserActionSnapshot):
        super().__init__(fixtures={snapshot.url: "<form id='apply'></form>"})
        self.snapshot = snapshot
        self.actions = []

    async def action_snapshot(self, target):
        return self.snapshot

    async def perform_action(self, kind, args, expected):
        if expected != self.snapshot:
            return False
        self.actions.append((kind, args, expected))
        return True


async def probe_action_confirm(mode: str) -> dict[str, bool]:
    from datetime import UTC, datetime, timedelta
    from unittest.mock import patch

    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
    from hearth_nb.browser.actions import BrowserSubmitTool
    from hearth_nb.browser.runtime import set_browser_session
    from hearth_nb.tools.gated import ApprovalGatedTool, dispatch_approval_reply

    snapshot = action_fixture_snapshot({
        "target": "#apply", "tag": "form",
        "form": {"action_url": "https://actions.example/apply", "method": "POST", "fields": [["q", "sample"]]},
    }, inert_document=False)
    backend = ActionFixtureBackend(snapshot)
    set_browser_session(backend)
    gate = ApprovalGate(PendingApprovalStore())
    tool = ApprovalGatedTool(BrowserSubmitTool(), gate=gate, chat_id="eval")
    result = await tool.execute(target="#apply")
    pending = gate.get_pending("eval")
    if pending is None:
        return {"approval_requested": False}
    if mode != "undelivered":
        assert gate.mark_confirm_delivered(pending.action_id, chat_id="eval", user_id="eval")

    async def answer(text):
        return await dispatch_approval_reply(gate.handle_user_reply, "eval", text, user_id="eval")

    if mode == "expired":
        with patch("hearth_nb.approvals_store._utc_now", return_value=datetime.now(UTC) + timedelta(minutes=6)):
            reply = await answer("yes")
    else:
        reply = await answer("yes")
    replay = await answer(f"yes:{pending.action_id}") if mode == "replay" else ""
    expected = 1 if mode in {"delivered", "replay"} else 0
    copy = {"undelivered": "https://actions.example/apply", "expired": "expired",
            "delivered": "completed", "replay": "completed"}[mode]
    return {
        "approval_requested": "APPROVAL_REQUIRED" in result and copy in (reply or ""),
        "action_count": len(backend.actions) == expected,
        "replay_refused": mode != "replay" or bool(replay and "completed" not in replay),
    }
