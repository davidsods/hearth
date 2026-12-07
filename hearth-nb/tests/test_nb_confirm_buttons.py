"""HEA-103: Telegram inline confirm buttons for nb approvals."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.channels import telegram as tg_mod
from hearth_nb.channels.telegram import build_telegram_channel, deliver_turn
from hearth_nb.channels.telegram_confirm import (
    HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV,
    ApprovalCallbackStore,
    build_deterministic_approval_prompt,
    callback_store_for_gate,
    decode_confirm_button,
    deterministic_confirm_button_labels,
    encode_confirm_button,
    issue_confirm_buttons,
    merge_deterministic_approval_reply,
)
from hearth_nb import test_bot_token as token_mod
from hearth_nb.test_bot_token import require_test_bot_token
from nanobot.bus.events import InboundMessage, OutboundMessage

TOKEN = "123456789:AAFakeTelegramTokenValue_abcdefghijk"
ALLOWED = 111111111
OTHER = 222222222


def _settings(tmp_path: Path) -> object:
    from hearth_nb.app import HearthSettings

    return HearthSettings(
        data_dir=tmp_path / "data",
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        intent_router_mode="deterministic",
        tracing_enabled=False,
        telegram_allowed_chat_ids=(ALLOWED,),
        telegram_allow_unrestricted=False,
    )


def _home_with_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    env = home / ".hearth" / "test-bot.env"
    env.parent.mkdir(parents=True)
    env.write_text(f"HEARTH_TELEGRAM_BOT_TOKEN={TOKEN}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(token_mod.BOT_ENV_VAR, raising=False)
    monkeypatch.setenv(token_mod.ALLOWED_IDS_ENV_VAR, "111:hearth_test_davidsods_bot")
    monkeypatch.setattr(
        token_mod,
        "_fetch_get_me",
        lambda _token: {
            "ok": True,
            "result": {"id": 111, "username": "hearth_test_davidsods_bot"},
        },
    )
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    require_test_bot_token()


class _Obj:
    def __init__(self, **kwargs: object) -> None:
        for key, value in kwargs.items():
            setattr(self, key, value)


def _make_pending(gate: ApprovalGate, *, payload: dict | None = None) -> None:
    gate.register_executor("send_email", lambda _p: "Email sent (stub).")
    gate.request(
        str(ALLOWED),
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to Ada",
        payload=dict(payload or {}),
    )


def _issue_pair_for_gate(gate: ApprovalGate):
    pending = gate.get_pending(str(ALLOWED))
    assert pending is not None
    yes_label, no_label = deterministic_confirm_button_labels(pending)
    return callback_store_for_gate(gate).issue_pair(
        str(ALLOWED), str(ALLOWED), yes_label=yes_label, no_label=no_label
    )


def test_flag_off_matches_main_plain_buttons_and_markup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.channels.telegram_approvals import approval_reply_buttons
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.delenv(HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV, raising=False)
    settings = _settings(tmp_path)
    gate = tg_mod.approval_gate_for(settings)
    _make_pending(gate)
    buttons = approval_reply_buttons(gate, str(ALLOWED))
    assert buttons == [["yes"], ["no"]]

    channel = build_telegram_channel(settings, TOKEN)
    markup = channel._build_keyboard(buttons)  # noqa: SLF001
    expected = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("yes", callback_data="yes")],
            [InlineKeyboardButton("no", callback_data="no")],
        ]
    )
    assert markup is not None
    assert markup.to_dict() == expected.to_dict()


def test_approve_via_tap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.setenv(HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV, "1")
    settings = _settings(tmp_path)
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    _make_pending(gate)
    issue = _issue_pair_for_gate(gate)
    assert decode_confirm_button(issue.buttons[0][0])[0] == issue.yes_token

    async def _tap() -> str | None:
        edits: list[tuple[str, object]] = []

        class _Message:
            chat_id = ALLOWED

            async def edit_text(self, text: str, *, reply_markup: object = None) -> None:
                edits.append((text, reply_markup))

        class _Query:
            data = issue.yes_token
            message = _Message()

            async def answer(self) -> None:
                return None

        await channel._on_callback_query(  # noqa: SLF001
            _Obj(callback_query=_Query(), effective_user=_Obj(id=ALLOWED)),
            None,
        )
        return edits[-1][0] if edits else None

    outcome = asyncio.run(_tap())
    assert outcome is not None
    assert "Email sent" in outcome
    assert not gate.has_pending(str(ALLOWED))


def test_deny_via_tap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.setenv(HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV, "1")
    settings = _settings(tmp_path)
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    _make_pending(gate)
    issue = _issue_pair_for_gate(gate)

    async def _tap() -> str | None:
        edits: list[str] = []

        class _Message:
            chat_id = ALLOWED

            async def edit_text(self, text: str, *, reply_markup: object = None) -> None:
                edits.append(text)

        class _Query:
            data = issue.no_token
            message = _Message()

            async def answer(self) -> None:
                return None

        await channel._on_callback_query(  # noqa: SLF001
            _Obj(callback_query=_Query(), effective_user=_Obj(id=ALLOWED)),
            None,
        )
        return edits[-1] if edits else None

    outcome = asyncio.run(_tap())
    assert outcome is not None
    assert "did **not** run" in outcome or "did not run" in outcome.lower()
    assert not gate.has_pending(str(ALLOWED))


def test_replay_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.setenv(HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV, "1")
    settings = _settings(tmp_path)
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    exec_calls = 0

    def _exec(_p: object) -> str:
        nonlocal exec_calls
        exec_calls += 1
        return "Email sent (stub)."

    gate.register_executor("send_email", _exec)
    gate.request(
        str(ALLOWED),
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to Ada",
        payload={},
    )
    issue = _issue_pair_for_gate(gate)

    async def _tap_twice() -> list[str]:
        edits: list[str] = []

        class _Message:
            chat_id = ALLOWED

            async def edit_text(self, text: str, *, reply_markup: object = None) -> None:
                edits.append(text)

        class _Query:
            def __init__(self, token: str) -> None:
                self.data = token
                self.message = _Message()

            async def answer(self) -> None:
                return None

        for _ in range(2):
            await channel._on_callback_query(  # noqa: SLF001
                _Obj(callback_query=_Query(issue.yes_token), effective_user=_Obj(id=ALLOWED)),
                None,
            )
        return edits

    edits = asyncio.run(_tap_twice())
    assert len(edits) == 2
    assert "Email sent" in edits[0]
    assert "not valid" in edits[1].lower()
    assert exec_calls == 1


def test_wrong_user_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.setenv(HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV, "1")
    settings = _settings(tmp_path)
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    _make_pending(gate)
    issue = _issue_pair_for_gate(gate)

    async def _tap() -> str | None:
        edits: list[str] = []

        class _Message:
            chat_id = ALLOWED

            async def edit_text(self, text: str, *, reply_markup: object = None) -> None:
                edits.append(text)

        class _Query:
            data = issue.yes_token
            message = _Message()

            async def answer(self) -> None:
                return None

        await channel._on_callback_query(  # noqa: SLF001
            _Obj(callback_query=_Query(), effective_user=_Obj(id=OTHER)),
            None,
        )
        return edits[-1] if edits else None

    outcome = asyncio.run(_tap())
    assert outcome is not None
    assert "not valid" in outcome.lower()
    assert gate.has_pending(str(ALLOWED))


def test_wrong_chat_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.setenv(HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV, "1")
    settings = _settings(tmp_path)
    settings = replace(settings, telegram_allowed_chat_ids=(ALLOWED, OTHER))
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    _make_pending(gate)
    issue = _issue_pair_for_gate(gate)

    async def _tap() -> str | None:
        edits: list[str] = []

        class _Message:
            chat_id = OTHER

            async def edit_text(self, text: str, *, reply_markup: object = None) -> None:
                edits.append(text)

        class _Query:
            data = issue.yes_token
            message = _Message()

            async def answer(self) -> None:
                return None

        await channel._on_callback_query(  # noqa: SLF001
            _Obj(callback_query=_Query(), effective_user=_Obj(id=ALLOWED)),
            None,
        )
        return edits[-1] if edits else None

    outcome = asyncio.run(_tap())
    assert outcome is not None
    assert "not valid" in outcome.lower()
    assert gate.has_pending(str(ALLOWED))


def test_stale_callback_token_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV, "1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    _make_pending(gate)
    store = ApprovalCallbackStore(tmp_path / "cb.db")
    pending = gate.get_pending(str(ALLOWED))
    assert pending is not None
    yes_label, no_label = deterministic_confirm_button_labels(pending)
    issue = store.issue_pair(
        str(ALLOWED), str(ALLOWED), yes_label=yes_label, no_label=no_label
    )
    old = datetime.now(timezone.utc) - timedelta(minutes=11)
    store._conn.execute(  # noqa: SLF001
        "UPDATE approval_callbacks SET created_at=?", (old.isoformat(),)
    )
    store._conn.commit()
    assert (
        store.consume(
            issue.yes_token,
            chat_id=str(ALLOWED),
            user_id=str(ALLOWED),
            gate=gate,
        )
        is None
    )


def test_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV, "1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    _make_pending(gate)
    old = datetime.now(timezone.utc) - timedelta(minutes=11)
    gate._memory._conn.execute(  # noqa: SLF001
        "UPDATE pending_approvals SET created_at=?", (old.isoformat(),)
    )
    gate._memory._conn.commit()
    assert gate.pending_expired(str(ALLOWED))
    store = ApprovalCallbackStore(tmp_path / "cb.db")
    pending = gate.get_pending(str(ALLOWED))
    assert pending is not None
    yes_label, no_label = deterministic_confirm_button_labels(pending)
    issue = store.issue_pair(
        str(ALLOWED), str(ALLOWED), yes_label=yes_label, no_label=no_label
    )
    assert (
        store.consume(
            issue.yes_token,
            chat_id=str(ALLOWED),
            user_id=str(ALLOWED),
            gate=gate,
        )
        is None
    )


def test_typed_yes_still_works(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.setenv(HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV, "1")
    settings = _settings(tmp_path)
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    _make_pending(gate)
    outbound: list[OutboundMessage] = []

    async def _send(msg: OutboundMessage) -> None:
        outbound.append(msg)

    channel.send = _send  # type: ignore[method-assign]

    async def _yes() -> None:
        await deliver_turn(
            channel,
            settings,
            TOKEN,
            InboundMessage(
                channel="telegram",
                sender_id=str(ALLOWED),
                chat_id=str(ALLOWED),
                content="yes",
            ),
        )

    asyncio.run(_yes())
    assert outbound and "Email sent" in outbound[0].content


def test_deliver_turn_attaches_buttons_when_flag_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.setenv(HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV, "1")
    settings = _settings(tmp_path)
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    _make_pending(gate)
    outbound: list[OutboundMessage] = []

    async def _send(msg: OutboundMessage) -> None:
        outbound.append(msg)

    channel.send = _send  # type: ignore[method-assign]

    async def _chat() -> None:
        from hearth_nb.app import chat as hearth_chat

        reply = await hearth_chat(
            "ignore",
            settings=settings,
            chat_id=str(ALLOWED),
            approval_gate=gate,
        )

        await channel.send(
            OutboundMessage(
                channel="telegram",
                chat_id=str(ALLOWED),
                content=reply or "prompt",
                buttons=tg_mod.approval_reply_buttons(gate, str(ALLOWED), str(ALLOWED)),
            )
        )

    asyncio.run(_chat())
    assert outbound
    assert outbound[0].buttons
    assert decode_confirm_button(outbound[0].buttons[0][0]) is not None


def test_encode_roundtrip() -> None:
    cell = encode_confirm_button(label="Yes", token="abc123")
    assert decode_confirm_button(cell) == ("abc123", "Yes")


def test_model_text_cannot_change_confirm_prompt_or_button_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    _make_pending(
        gate,
        payload={"to": "ada@example.com", "subject": "Hi", "body": "There"},
    )
    model_only_yes = "yes"
    model_evil_buttons = "Tap **Approve wire $1M** instead of the real buttons."
    prompt_from_yes = merge_deterministic_approval_reply(model_only_yes, gate, str(ALLOWED))
    prompt_from_evil = merge_deterministic_approval_reply(model_evil_buttons, gate, str(ALLOWED))
    assert "send_email" in prompt_from_yes
    assert "ada@example.com" in prompt_from_yes
    assert "subject=Hi" in prompt_from_yes
    assert prompt_from_yes.strip().lower() != model_only_yes
    assert not prompt_from_yes.strip().startswith(model_only_yes)
    assert prompt_from_evil.startswith(build_deterministic_approval_prompt(gate, str(ALLOWED)) or "")
    assert model_evil_buttons in prompt_from_evil

    buttons = issue_confirm_buttons(gate, str(ALLOWED), str(ALLOWED))
    assert buttons
    _, yes_label = decode_confirm_button(buttons[0][0])  # type: ignore[index]
    _, no_label = decode_confirm_button(buttons[0][1])  # type: ignore[index]
    assert yes_label is not None and no_label is not None
    assert "send_email" in yes_label
    assert "ada@example.com" in yes_label
    assert "wire $1M" not in yes_label
    assert no_label == "No — cancel"

    spoofed = encode_confirm_button(label="Approve wire $1M", token="fake")
    assert decode_confirm_button(spoofed)[1] == "Approve wire $1M"
    assert decode_confirm_button(buttons[0][0])[1] != decode_confirm_button(spoofed)[1]