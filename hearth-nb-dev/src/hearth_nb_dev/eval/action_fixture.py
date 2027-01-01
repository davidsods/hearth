"""Parse HEA-289 synthetic action fixtures and bind eval-only Telegram approval proof (test/eval only, HEA-348)."""

from contextlib import contextmanager
from dataclasses import replace
from typing import Any

from pydantic import TypeAdapter

from hearth_nb.browser.actions import BrowserActionSnapshot, ElementSnapshot


@contextmanager
def telegram_approval_proof(user_id, message_ids):
    from hearth_nb.approvals import _APPROVAL_USER_ID, _TELEGRAM_REPLY_IDS

    sender = _APPROVAL_USER_ID.set(str(user_id or ""))
    proof = _TELEGRAM_REPLY_IDS.set(message_ids)
    try:
        yield
    finally:
        _TELEGRAM_REPLY_IDS.reset(proof)
        _APPROVAL_USER_ID.reset(sender)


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


async def probe_action_confirm(mode: str) -> dict[str, bool]:
    import os
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from urllib.parse import urlsplit
    from unittest.mock import AsyncMock, Mock, patch

    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore, resolve_approval_reply
    from hearth_nb.browser.actions import BrowserClickTool
    from hearth_nb.browser.runtime import close_browser_turn_session, set_browser_session, take_browser_session
    from hearth_nb.channels import telegram
    from hearth_nb.egress_proxy import PermitRegistry, _handle_permit_request
    from hearth_nb.egress_proxy_client import browser_action_proxy
    from hearth_nb.tools.gated import ApprovalGatedTool

    chat, sender = "1001", "1002"
    host = "actions.example"
    target = {
        "click_target_visible": "#Apply_2",
        "click_target_private": "#private-choice",
        "click_target_redacted": "#GOCSPX-synthetic-only",
    }.get(mode, "#apply")
    form_value = {"short_on": "on", "long_overlap": "private", "click_target_private": "private-choice"}
    initial = action_fixture_snapshot({
        "target": target, "tag": "input", "attrs": [["type", "checkbox"]], "form": {
            "action_url": f"https://{host}/{'private-apply' if mode == 'long_overlap' else 'apply'}",
            "method": "POST", "fields": [["terms", form_value.get(mode, "accepted")]],
        },
    }, inert_document=False)
    live = initial
    checked = True
    actions, bindings = [], []
    registry = PermitRegistry()

    class Backend:
        async def action_snapshot(self, target):
            return replace(live, revision=f"terms.checked={checked}")

        async def perform_action(self, kind, args, expected):
            actions.append((kind, args, expected))
            if mode == "egress":
                sock = Mock()
                with (
                    patch("hearth_nb.egress_policy.egress_eval_mode_enabled", return_value=False),
                    patch("hearth_nb.egress_proxy._registry", registry),
                    patch("hearth_nb.egress_proxy_client._send",
                          lambda p: _handle_permit_request(p, authenticated=True)["ok"]),
                ):
                    with browser_action_proxy(host) as proxy:
                        token = urlsplit(proxy).password
                        bindings.append(registry.bind_action_socket(token, host, sock))
                bindings.extend((sock.shutdown.called, not registry.bind_action_socket(token, host, Mock())))
            return True

        async def close(self):
            pass

    async def reply(text):
        with telegram_approval_proof(sender, (50, None)):
            return await resolve_approval_reply(gate.handle_user_reply(
                chat, text, user_id=sender, telegram_message_ids=(50, None),
            ))

    async def tap_inline_yes(approval_id, message_id):
        settings = SimpleNamespace(telegram_allowed_chat_ids=(int(chat),), telegram_allow_unrestricted=False)
        channel = telegram.HearthTelegramChannel(telegram.TelegramConfig(), telegram.MessageBus(), settings)
        channel.send = AsyncMock()
        query = SimpleNamespace(
            data=f"yes:{approval_id}", answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
            message=SimpleNamespace(chat_id=int(chat), message_id=message_id),
        )
        update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=int(sender)))
        with patch.object(telegram, "approval_gate_for", return_value=gate):
            await channel._on_callback_query(update, None)
        return channel.send.await_args.args[0].content

    flags = {"HEARTH_NB_BROWSER_ENABLED": "1", "HEARTH_NB_BROWSER_ACTIONS_ENABLED": "1",
             "HEARTH_NB_EGRESS_PROXY_PORT": "18443"}
    with patch.dict(os.environ, flags):
        gate = ApprovalGate(PendingApprovalStore())
        set_browser_session(Backend())
        with telegram_approval_proof(sender, (1, None)):
            result = await ApprovalGatedTool(BrowserClickTool(), gate=gate, chat_id=chat).execute(target=target)
        await close_browser_turn_session()
        pending = gate.get_pending(chat)
        if mode.startswith("click_target_"):
            if pending:
                take_browser_session((chat, sender))
                gate.handle_user_reply(chat, "no", user_id=sender)
            if mode == "click_target_visible":
                prompt = pending.payload["confirm_prompt"] if pending else ""
                return {"exact_target_on_card": f" {target} " in prompt and prompt in result and not result.is_error,
                        "no_action_before_approval": not actions}
            return {"no_pending_approval": pending is None,
                    "safe_refusal": result.is_error and "can't safely show the click target" in result
                    and target.removeprefix("#") not in result,
                    "no_action": not actions}
        if mode == "long_overlap" or not pending:
            if mode == "long_overlap":
                if pending:
                    take_browser_session((chat, sender))
                    gate.handle_user_reply(chat, "no", user_id=sender)
                return {"approval_refused": not pending and "TOOL_ERROR" in result, "no_action": not actions}
            return {"approval_requested": False}
        prompt = pending.payload["confirm_prompt"]
        if mode != "undelivered":
            assert gate.mark_confirm_delivered(pending.action_id, chat_id=chat, user_id=sender, message_ids=[10])
        if mode == "checked":
            checked = False
        elif mode == "form_action":
            element = initial.elements[0]
            live = replace(initial, elements=(replace(element, form=replace(element.form, action_url=f"https://{host}/changed")),))
        before_yes = len(actions)
        if mode in {"inline_yes", "inline_yes_invalid", "inline_yes_replay"}:
            invalid = mode == "inline_yes_invalid"
            with patch.dict(os.environ, {"HEARTH_NB_CONFIRM_BUTTONS_ENABLED": "1"}):
                answer = await tap_inline_yes(pending.action_id, 11 if invalid else 10)
                replay = await tap_inline_yes(pending.action_id, 10) if mode == "inline_yes_replay" else ""
            current = gate.get_pending(chat)
            take_browser_session((chat, sender))
            gate.handle_user_reply(chat, "no", user_id=sender)
            return {"approval_requested": "APPROVAL_REQUIRED" in result,
                    "decision_correct": ("does not match" if invalid else "completed") in answer,
                    "action_count": before_yes == 0 and len(actions) == int(not invalid),
                    "replay_refused": mode != "inline_yes_replay" or "approval changed" in replay,
                    "plan_retained_on_invalid_tap": not invalid or bool(current and current.action_id == pending.action_id)}
        now = datetime.now(UTC) + (timedelta(minutes=6) if mode == "expired" else timedelta())
        with patch("hearth_nb.approvals_store._browser_now", return_value=now):
            answer = await reply("yes")
        replay = await reply(f"yes:{pending.action_id}") if mode == "replay" else ""
        take_browser_session((chat, sender))
        gate.handle_user_reply(chat, "no", user_id=sender)
    expected = {"undelivered": "not been delivered", "expired": "expired", "checked": "TOOL_ERROR",
                "form_action": "TOOL_ERROR", "delivered": "completed", "replay": "completed", "egress": "completed",
                "short_on": "completed"}[mode]
    return {"approval_requested": "APPROVAL_REQUIRED" in result, "decision_correct": expected in (answer or ""),
            "action_count": len(actions) == int(expected == "completed"),
            "replay_refused": mode != "replay" or "no longer pending" in replay,
            "grant_revoked": mode != "egress" or bindings == [True, True, True],
            "prompt_usable": mode != "short_on" or prompt.startswith("I need your approval"),
            "submit_only_after_yes": mode != "short_on" or before_yes == 0}
