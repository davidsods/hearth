"""Hermetic Telegram channel: allow rules, one post-finalize send, no token leak."""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

import pytest

from hearth_nb.app import HearthSettings
from hearth_nb.approvals import ImpactTag, pending_confirm_delivered
from hearth_nb.capabilities_help import build_capabilities_help_reply
from hearth_nb.channels import telegram as tg_mod
from hearth_nb.channels.telegram import (
    accept_telegram_update,
    build_telegram_channel,
    deliver_turn,
    dispatch_inbound_once,
    install_log_redaction,
    telegram_chat_allowed,
)
from hearth_nb.channels.telegram_commands import build_telegram_help_reply, build_telegram_start_reply
from hearth_nb.documents.limits import oversize_reply
from hearth_nb.photos.limits import oversize_photo_reply
from hearth_nb_dev.eval.capture import load_draft_from_store, telegram_badreply_reply
from hearth_nb import tracing as trace_db
from nanobot.bus.events import InboundMessage, OutboundMessage
from hearth_nb.integrity_hook import finalize_turn_reply
from hearth_nb import test_bot_token as token_mod
from hearth_nb.test_bot_token import require_test_bot_token
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

TOKEN = "123456789:AAFakeTelegramTokenValue_abcdefghijk"
ALLOWED = 111111111
OTHER = 222222222
_STALE_TELEGRAM_BLOCKLIST = (
    "nanobot.webui",
    "nanobot.gateway",
    "nanobot.webui.remote_pairing",
)


@pytest.fixture(autouse=True)
def _clear_stale_blocked_imports_before_telegram_tests() -> None:
    """``build_telegram_channel`` rejects blocked imports left from unrelated tests."""
    for name in _STALE_TELEGRAM_BLOCKLIST:
        sys.modules.pop(name, None)


def _settings(tmp_path: Path, base_url: str, **overrides: object) -> HearthSettings:
    values: dict[str, object] = {
        "ollama_base_url": base_url,
        "ollama_model": "llama3.2",
        "ollama_num_ctx": 4096,
        "ollama_api_key": "ollama",
        "ollama_keep_alive": "30m",
        "ollama_preload_on_startup": False,
        "ollama_reasoning_effort": None,
        "data_dir": tmp_path / "data",
        "intent_router_mode": "deterministic",
        "tracing_enabled": True,
        "telegram_allowed_chat_ids": (ALLOWED,),
        "telegram_allow_unrestricted": False,
    }
    values.update(overrides)
    return HearthSettings(**values)  # type: ignore[arg-type]


def _home_with_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    env_path = home / ".hearth" / "test-bot.env"
    env_path.parent.mkdir(parents=True)
    env_path.write_text(f"HEARTH_TELEGRAM_BOT_TOKEN={TOKEN}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(token_mod.BOT_ENV_VAR, raising=False)
    monkeypatch.setenv(token_mod.ALLOWED_IDS_ENV_VAR, "111:hearth_test_davidsods_bot")
    monkeypatch.setattr(
        token_mod, "_fetch_get_me", lambda _token: {"ok": True, "result": {"id": 111, "username": "hearth_test_davidsods_bot"}}
    )
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.delenv("HEARTH_TELEGRAM_ALLOW_UNRESTRICTED", raising=False)
    return home


class _Obj:
    def __init__(self, **kwargs: object) -> None:
        self.__dict__.update(kwargs)


def _update(chat_id: int, text: str) -> _Obj:
    chat = _Obj(id=chat_id, type="private")
    message = _Obj(message_id=1, chat_id=chat_id, chat=chat, text=text)
    user = _Obj(id=chat_id, username=None, first_name="Ada")
    return _Obj(message=message, effective_user=user, update_id=1)


def test_chat_allowed_matches_daemon_rules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert telegram_chat_allowed(123, allowed=(), unrestricted=False) is False
    assert telegram_chat_allowed(123, allowed=(), unrestricted=True) is True
    assert telegram_chat_allowed(42, allowed=(42, 99), unrestricted=False) is True
    assert telegram_chat_allowed(7, allowed=(42, 99), unrestricted=True) is False
    assert telegram_chat_allowed(-100123, allowed=(-100123,), unrestricted=False) is True

    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_TELEGRAM_ALLOWED_CHAT_IDS", "42, -100")
    monkeypatch.setenv("HEARTH_TELEGRAM_ALLOW_UNRESTRICTED", "true")
    from hearth_nb.app import load_settings

    loaded = load_settings()
    assert loaded.telegram_allowed_chat_ids == (42, -100)
    assert loaded.telegram_allow_unrestricted is True
    assert (
        telegram_chat_allowed(
            7,
            allowed=loaded.telegram_allowed_chat_ids,
            unrestricted=loaded.telegram_allow_unrestricted,
        )
        is False
    )


def test_non_allowed_chat_is_dropped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home_with_token(tmp_path, monkeypatch)
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, require_test_bot_token())
    sent: list[object] = []

    async def _send(message: object) -> None:
        sent.append(message)

    channel.send = _send  # type: ignore[method-assign]
    asyncio.run(accept_telegram_update(channel, _update(OTHER, "hello from a stranger")))
    assert asyncio.run(dispatch_inbound_once(channel, settings, TOKEN)) is False
    assert sent == []
    assert channel.bus.inbound.empty()
    assert not (home / ".nanobot").exists()
    assert not any(path.name == "pairing.json" for path in tmp_path.rglob("*"))


def test_allow_unrestricted_accepts_when_allowlist_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_with_token(tmp_path, monkeypatch)
    settings = _settings(
        tmp_path,
        "http://127.0.0.1:11434/v1",
        telegram_allowed_chat_ids=(),
        telegram_allow_unrestricted=True,
    )
    channel = build_telegram_channel(settings, TOKEN)
    asyncio.run(accept_telegram_update(channel, _update(OTHER, "hello anywhere")))
    assert channel.bus.inbound.qsize() == 1
    queued = channel.bus.inbound.get_nowait()
    assert queued.chat_id == str(OTHER)
    assert queued.content == "hello anywhere"


def test_update_sends_once_after_finalize_and_hides_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    home = _home_with_token(tmp_path, monkeypatch)
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "pong"}]))
    server.start()
    order: list[str] = []
    sent: list[str] = []
    try:
        settings = _settings(tmp_path, server.base_url)
        token = require_test_bot_token()
        install_log_redaction(token)
        caplog.set_level(logging.INFO)
        logging.getLogger("hearth_nb.channels.telegram").info("seen token %s", token)
        channel = build_telegram_channel(settings, token)
        assert channel.config.streaming is False
        assert channel.supports_streaming is False
        assert all(command.command != "pairing" for command in channel.BOT_COMMANDS)
        assert "nanobot.webui" not in __import__("sys").modules
        assert "nanobot.gateway" not in __import__("sys").modules

        real_finalize = finalize_turn_reply

        def _spy_finalize(*args: object, **kwargs: object) -> str:
            text = real_finalize(*args, **kwargs)  # type: ignore[arg-type]
            order.append("finalize")
            return text

        monkeypatch.setattr(
            "hearth_nb.integrity_hook.finalize_turn_reply", _spy_finalize
        )

        async def _send(message: object) -> None:
            order.append("send")
            sent.append(str(getattr(message, "content", "")))

        channel.send = _send  # type: ignore[method-assign]
        user_text = f"hello {token}"

        async def _once() -> bool:
            await accept_telegram_update(channel, _update(ALLOWED, user_text))
            return await dispatch_inbound_once(channel, settings, token)

        assert asyncio.run(_once()) is True
    finally:
        server.stop()

    assert order == ["finalize", "send"]
    assert sent == ["pong"]
    assert TOKEN not in caplog.text
    blob = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in tmp_path.rglob("*")
        if path.is_file() and path != home / ".hearth" / "test-bot.env"
    )
    assert TOKEN not in blob
    assert not (home / ".nanobot").exists()
    assert (tmp_path / "data" / "nb").is_dir()


def test_start_and_help_match_daemon_capabilities_text() -> None:
    expected = build_capabilities_help_reply(web_research_enabled=True)
    assert build_telegram_help_reply(web_research_enabled=True) == expected
    assert expected.startswith("I'm Hearth.")
    start = build_telegram_start_reply(first_name="Ada")
    assert "Hearth" in start
    assert "/help" in start


def test_slash_help_handler_replies_without_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_with_token(tmp_path, monkeypatch)
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, TOKEN)
    sent: list[str] = []

    async def _reply_text(text: str) -> None:
        sent.append(text)

    async def _run() -> None:
        message = _Obj(
            message_id=1,
            chat_id=ALLOWED,
            chat=_Obj(id=ALLOWED, type="private"),
            text=None,
        )

        class _Msg:
            reply_text = _reply_text

        message.reply_text = _reply_text  # type: ignore[attr-defined]
        update = _Obj(message=message, effective_user=_Obj(first_name="Ada"))
        await channel._on_help(update, None)  # noqa: SLF001

    asyncio.run(_run())
    assert sent == [build_capabilities_help_reply(web_research_enabled=True)]
    assert channel.bus.inbound.empty()


def test_slash_start_handler_does_not_enqueue_bus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_with_token(tmp_path, monkeypatch)
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, TOKEN)
    sent: list[str] = []

    async def _run() -> None:
        message = _Obj(
            message_id=1,
            chat_id=ALLOWED,
            chat=_Obj(id=ALLOWED, type="private"),
        )

        async def _reply_text(text: str) -> None:
            sent.append(text)

        message.reply_text = _reply_text  # type: ignore[attr-defined]
        update = _Obj(message=message, effective_user=_Obj(first_name="Ada"))
        await channel._on_start(update, None)  # noqa: SLF001

    asyncio.run(_run())
    assert sent == [build_telegram_start_reply(first_name="Ada")]
    assert channel.bus.inbound.empty()


def test_badreply_writes_loadable_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    db = tmp_path / "data" / "traces.db"
    store = trace_db.TraceStore(db)
    trace_id = "abc123deadbeef" * 2
    now = time.time()
    try:
        store.upsert_turn(
            {
                "trace_id": trace_id,
                "started_at": now,
                "ended_at": now + 1,
                "duration_ms": 50.0,
                "source": "hearth-nb",
                "channel": "telegram",
                "chat_ref": trace_db.chat_ref(f"telegram:{ALLOWED}"),
                "user_message": "broken turn sample",
                "intent": "",
                "tool_profile": "none",
                "tools_offered": [],
                "tools_invoked": [],
                "model": "llama3.2",
                "num_ctx": 4096,
                "final_reply": "wrong answer",
                "status": "ok",
                "error": "",
                "retries": 0,
                "label": "",
            }
        )
    finally:
        store.close()
    capture_dir = tmp_path / "captures"
    monkeypatch.setenv("HEARTH_EVAL_CAPTURE_DIR", str(capture_dir))
    monkeypatch.setattr(trace_db, "get_tracing", lambda _settings: None)
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    reply = telegram_badreply_reply(settings, ALLOWED, "")
    assert reply is not None
    assert "broken turn sample" in reply
    assert not capture_dir.exists()
    reply = telegram_badreply_reply(settings, ALLOWED, f"save {trace_id}")
    assert reply is not None
    assert "Saved" in reply
    drafts = list(capture_dir.glob("*.yaml"))
    assert len(drafts) == 1
    store2 = trace_db.TraceStore(db)
    try:
        load_draft_from_store(store2, trace_id)
    finally:
        store2.close()


async def _deliver_telegram_yes(
    channel: tg_mod.HearthTelegramChannel,
    settings: HearthSettings,
    token: str,
) -> None:
    await deliver_turn(
        channel,
        settings,
        token,
        InboundMessage(
            channel="telegram",
            sender_id=str(ALLOWED),
            chat_id=str(ALLOWED),
            content="yes",
        ),
    )


def test_telegram_send_raises_leaves_confirm_undelivered_yes_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_with_token(tmp_path, monkeypatch)
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    runs: list[str] = []
    gate.register_executor(
        "send_email",
        lambda _payload: runs.append("ran") or "Email sent (stub).",
    )
    gate.request(
        str(ALLOWED),
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to Ada",
        payload={},
    )
    pending = gate.get_pending(str(ALLOWED))
    assert pending is not None
    assert not pending_confirm_delivered(pending)

    async def _send_fail(_msg: OutboundMessage) -> None:
        raise OSError("telegram send failed")

    channel.send = _send_fail  # type: ignore[method-assign]
    asyncio.run(_deliver_telegram_yes(channel, settings, TOKEN))
    assert runs == []
    assert gate.has_pending(str(ALLOWED))
    pending_after = gate.get_pending(str(ALLOWED))
    assert pending_after is not None and not pending_confirm_delivered(pending_after)


def test_routine_proposal_telegram_send_raises_yes_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_with_token(tmp_path, monkeypatch)
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    from hearth_nb.skills.enable import make_skill_enable_executor
    from hearth_nb.skills.routines import Routines

    routines = Routines(settings.data_dir)
    gate.register_executor("skill_enable", make_skill_enable_executor(routines.skills))
    gate.request(
        str(ALLOWED),
        action_type="skill_enable",
        impact=ImpactTag.BEHAVIOR,
        summary="turn on the routine 'gym log'. when I say gym, log it",
        payload={"skill_id": "gym-log", "name": "gym log"},
    )
    pending = gate.get_pending(str(ALLOWED))
    assert pending is not None
    assert not pending_confirm_delivered(pending)

    async def _send_fail(_msg: OutboundMessage) -> None:
        raise OSError("telegram send failed")

    channel.send = _send_fail  # type: ignore[method-assign]
    asyncio.run(_deliver_telegram_yes(channel, settings, TOKEN))
    rec = routines.skills.get("gym-log")
    assert rec is None or rec.status.value != "enabled"
    pending_after = gate.get_pending(str(ALLOWED))
    assert pending_after is not None and not pending_confirm_delivered(pending_after)


def test_telegram_confirm_gate_undelivered_yes_refuses_then_delivered_yes_executes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Channel path: first yes re-shows confirm (no execute); after outbound, yes runs."""
    _home_with_token(tmp_path, monkeypatch)
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    runs: list[str] = []
    gate.register_executor(
        "send_email",
        lambda _payload: runs.append("ran") or "Email sent (stub).",
    )
    gate.request(
        str(ALLOWED),
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to Ada",
        payload={},
    )
    pending = gate.get_pending(str(ALLOWED))
    assert pending is not None
    assert not pending_confirm_delivered(pending)

    outbound: list[OutboundMessage] = []

    async def _send(msg: OutboundMessage) -> None:
        outbound.append(msg)

    channel.send = _send  # type: ignore[method-assign]
    asyncio.run(_deliver_telegram_yes(channel, settings, TOKEN))
    assert runs == []
    assert gate.has_pending(str(ALLOWED))
    assert outbound and (
        "need your approval" in outbound[0].content.lower()
        or "explicit yes or no" in outbound[0].content.lower()
    )
    pending_mid = gate.get_pending(str(ALLOWED))
    assert pending_mid is not None and pending_confirm_delivered(pending_mid)

    outbound.clear()
    asyncio.run(_deliver_telegram_yes(channel, settings, TOKEN))
    assert runs == ["ran"]
    assert not gate.has_pending(str(ALLOWED))
    assert outbound and "Email sent" in outbound[0].content


def test_approval_yes_no_text_and_buttons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_with_token(tmp_path, monkeypatch)
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    gate.register_executor("send_email", lambda _p: "Email sent (stub).")
    summary = "Send email to Ada"
    gate.request(
        str(ALLOWED),
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary=summary,
        payload={},
    )
    outbound: list[OutboundMessage] = []

    async def _send(msg: OutboundMessage) -> None:
        outbound.append(msg)

    channel.send = _send  # type: ignore[method-assign]

    async def _decline() -> None:
        await deliver_turn(
            channel,
            settings,
            TOKEN,
            InboundMessage(
                channel="telegram",
                sender_id=str(ALLOWED),
                chat_id=str(ALLOWED),
                content="no",
            ),
        )

    asyncio.run(_decline())
    assert len(outbound) == 1
    assert "did **not** run" in outbound[0].content
    assert outbound[0].buttons == []

    gate.request(
        str(ALLOWED),
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary=summary,
        payload={},
    )

    outbound.clear()
    asyncio.run(_deliver_telegram_yes(channel, settings, TOKEN))
    asyncio.run(_deliver_telegram_yes(channel, settings, TOKEN))
    assert len(outbound) >= 1
    assert "Email sent" in outbound[-1].content

    gate.request(
        str(ALLOWED),
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary=summary,
        payload={},
    )

    outbound.clear()
    asyncio.run(_deliver_telegram_yes(channel, settings, TOKEN))
    asyncio.run(_deliver_telegram_yes(channel, settings, TOKEN))
    assert outbound[-1].content


def test_pending_approval_reply_is_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.thread_history import ThreadHistory

    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.setenv("HEARTH_NB_THREAD_HISTORY_ENABLED", "1")
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1", thread_history_enabled=True)
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    gate.register_executor("send_email", lambda _p: "Email sent (stub).")
    gate.request(
        str(ALLOWED),
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to Ada",
        payload={},
    )
    outbound: list[OutboundMessage] = []

    async def _send(msg: OutboundMessage) -> None:
        outbound.append(msg)

    channel.send = _send  # type: ignore[method-assign]
    asyncio.run(
        deliver_turn(
            channel,
            settings,
            TOKEN,
            InboundMessage(
                channel="telegram",
                sender_id=str(ALLOWED),
                chat_id=str(ALLOWED),
                content="no",
            ),
        )
    )
    assert outbound and "did **not** run" in outbound[0].content
    replay = ThreadHistory(tmp_path / "data" / "nb", str(ALLOWED), settings.ollama_num_ctx).messages(10_000)
    assert replay[0] == {"role": "user", "content": "no"}
    assert replay[1]["role"] == "assistant"
    assert "did **not** run" in replay[1]["content"]
    assert "Send email to Ada" in replay[1]["content"]


def test_callback_query_routes_button_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_with_token(tmp_path, monkeypatch)
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    gate.register_executor("send_email", lambda _p: "Email sent (stub).")
    gate.request(
        str(ALLOWED),
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email",
        payload={},
    )

    class _Query:
        def __init__(self) -> None:
            self.data = "yes"
            self.message = _Obj(chat_id=ALLOWED, chat=_Obj(type="private"))

        async def answer(self) -> None:
            return None

    update = _Obj(
        callback_query=_Query(),
        effective_user=_Obj(id=ALLOWED, first_name="Ada"),
    )

    async def _tap() -> None:
        await channel._on_callback_query(update, None)  # noqa: SLF001
        assert await dispatch_inbound_once(channel, settings, TOKEN) is True

    outbound: list[OutboundMessage] = []

    async def _send(msg: OutboundMessage) -> None:
        outbound.append(msg)

    channel.send = _send  # type: ignore[method-assign]
    asyncio.run(_tap())
    asyncio.run(_tap())
    assert outbound and "Email sent" in outbound[-1].content


def test_oversized_document_refusal_matches_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_with_token(tmp_path, monkeypatch)
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, TOKEN)
    sent: list[str] = []

    async def _send(msg: OutboundMessage) -> None:
        sent.append(str(msg.content))

    channel.send = _send  # type: ignore[method-assign]
    message = _Obj(caption="summarize", chat_id=ALLOWED)
    document = _Obj(
        file_name="huge.pdf",
        mime_type="application/pdf",
        file_unique_id="uniq1",
        file_id="file-id",
        file_size=20_000_000,
    )

    async def _doc() -> None:
        await channel._process_inbound_document(message, ALLOWED, document)  # noqa: SLF001

    asyncio.run(_doc())
    assert sent == [oversize_reply(settings.document_max_bytes)]


def test_oversized_photo_skips_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.setenv("HEARTH_NB_PHOTOS_ENABLED", "1")
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, TOKEN)
    sent: list[str] = []
    get_file_calls = 0

    async def _send(msg: OutboundMessage) -> None:
        sent.append(str(msg.content))

    class _Bot:
        async def get_file(self, _file_id: str) -> object:
            nonlocal get_file_calls
            get_file_calls += 1
            raise AssertionError("get_file should not run for oversize photos")

    channel.send = _send  # type: ignore[method-assign]
    channel._app = _Obj(bot=_Bot())  # noqa: SLF001
    photo_sizes = [
        _Obj(file_id="small", file_size=100, width=1, height=1),
        _Obj(file_id="large", file_size=50_000_000, width=2, height=2),
    ]
    message = _Obj(message_id=9, chat_id=ALLOWED, chat=_Obj(id=ALLOWED, type="private"), photo=photo_sizes)

    async def _photo() -> None:
        await channel._process_inbound_photo(message, ALLOWED, photo_sizes)  # noqa: SLF001

    asyncio.run(_photo())
    assert get_file_calls == 0
    assert sent == [oversize_photo_reply()]


def test_photo_flag_off_ignores_update_like_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_NB_PHOTOS_ENABLED", raising=False)
    _home_with_token(tmp_path, monkeypatch)
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, TOKEN)
    sent: list[str] = []

    async def _send(msg: OutboundMessage) -> None:
        sent.append(str(msg.content))

    channel.send = _send  # type: ignore[method-assign]
    photo_sizes = [_Obj(file_id="p1", file_size=100, width=10, height=10)]
    message = _Obj(
        message_id=10,
        chat_id=ALLOWED,
        chat=_Obj(id=ALLOWED, type="private"),
        photo=photo_sizes,
    )
    user = _Obj(id=ALLOWED, first_name="Ada")
    asyncio.run(accept_telegram_update(channel, _Obj(message=message, effective_user=user)))
    assert channel.bus.inbound.empty()
    assert sent == []
