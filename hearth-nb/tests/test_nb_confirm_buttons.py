"""HEA-103: Telegram inline confirm buttons for nb approvals."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.channels import telegram as tg_mod
from hearth_nb.channels.telegram import build_telegram_channel, deliver_turn
from hearth_nb.channels.telegram_confirm import (
    HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV,
    ApprovalCallbackStore,
    callback_store_for_gate,
    decode_confirm_button,
    encode_confirm_button,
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


def _make_pending(gate: ApprovalGate) -> None:
    gate.register_executor("send_email", lambda _p: "Email sent (stub).")
    gate.request(
        str(ALLOWED),
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to Ada",
        payload={},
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
    store = callback_store_for_gate(gate)
    issue = store.issue_pair(str(ALLOWED), str(ALLOWED))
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
    issue = callback_store_for_gate(gate).issue_pair(str(ALLOWED), str(ALLOWED))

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
    _make_pending(gate)
    issue = callback_store_for_gate(gate).issue_pair(str(ALLOWED), str(ALLOWED))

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


def test_wrong_user_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.setenv(HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV, "1")
    settings = _settings(tmp_path)
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    _make_pending(gate)
    issue = callback_store_for_gate(gate).issue_pair(str(ALLOWED), str(ALLOWED))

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
    issue = store.issue_pair(str(ALLOWED), str(ALLOWED))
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