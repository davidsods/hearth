"""HEA-70: older thread turns fold into one stored, redacted summary."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from hearth_daemon.approvals import ApprovalGate
from hearth_daemon.config import Settings
from hearth_daemon.context_budget import history_token_budget
from hearth_daemon.memory import MemoryStore
from hearth_daemon.session import ConversationService
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.thread_summary import (
    THREAD_SUMMARY_MAX_TOKENS,
    estimate_text_tokens,
    guard_web_tool_text,
    prepare_thread_context,
)


def _pad_messages(memory: MemoryStore, chat_id: str, chars: int) -> None:
    chunk = "padding " * 40
    remaining = chars
    while remaining > 0:
        piece = chunk[:remaining]
        memory.append_message(chat_id, "user", piece)
        remaining -= len(piece)


def _service(tmp_path: Path, memory: MemoryStore, *, flag_on: bool = True) -> ConversationService:
    return ConversationService(
        memory=memory,
        approvals=ApprovalGate(memory),
        skills=SkillRegistry(memory, tmp_path / "skills"),
        agent=MagicMock(),
        settings=Settings(
            thread_summary_enabled=flag_on,
            intent_router_mode="deterministic",
        ),
    )


@pytest.mark.asyncio
async def test_flag_off_long_thread_stores_no_summary(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    service = _service(tmp_path, memory, flag_on=False)
    memory.append_message(
        "chat",
        "user",
        "Remember for this conversation: the garage code is 4821.",
    )
    _pad_messages(memory, "chat", 120_000)

    import hearth_daemon.session as session_mod
    from hearth_daemon.agent import chat as real_chat

    session_mod.chat = AsyncMock(return_value="trimmed history only")  # type: ignore[assignment]
    try:
        await service.handle_turn("chat", "What is the garage code?")
    finally:
        session_mod.chat = real_chat  # type: ignore[assignment]
    assert memory.get_thread_summary("chat") is None


@pytest.mark.asyncio
async def test_short_thread_stores_no_summary(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    service = _service(tmp_path, memory)
    memory.append_message(
        "chat",
        "user",
        "Remember for this conversation: the garage code is 4821.",
    )
    import hearth_daemon.session as session_mod
    from hearth_daemon.agent import chat as real_chat

    session_mod.chat = AsyncMock(side_effect=AssertionError("model should not run"))  # type: ignore[assignment]
    try:
        turn = await service.handle_turn("chat", "What is the garage code?")
    finally:
        session_mod.chat = real_chat  # type: ignore[assignment]
    assert "4821" in turn.reply
    assert memory.get_thread_summary("chat") is None


@pytest.mark.asyncio
async def test_long_thread_fact_survives_and_is_idempotent(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    chat = "chat"
    memory.append_message(
        chat,
        "user",
        "Remember for this conversation: the garage code is 4821.",
    )
    _pad_messages(memory, chat, 120_000)
    calls = {"n": 0}

    async def _caller(notes: str) -> str:
        calls["n"] += 1
        return notes + "\nThere are 99999 widgets."

    budget = history_token_budget(4096, tool_count=0, page_fetch_reserve=0)
    prior = memory.get_recent_messages(chat, limit=400)
    first = await prepare_thread_context(
        memory=memory,
        chat_id=chat,
        prior=prior,
        token_budget=budget,
        history_limit=12,
        current_user_text="What is the garage code?",
        model_caller=_caller,
    )
    assert first.failed is False
    assert "4821" in first.summary_text
    assert "99999" not in first.summary_text
    assert "widgets" not in first.summary_text
    assert estimate_text_tokens(first.summary_text) <= THREAD_SUMMARY_MAX_TOKENS
    stored = memory.get_thread_summary(chat)
    assert stored is not None
    assert stored.summarizer_temperature == 0.0
    updated = stored.updated_at

    second = await prepare_thread_context(
        memory=memory,
        chat_id=chat,
        prior=prior,
        token_budget=budget,
        history_limit=12,
        current_user_text="What is the garage code?",
        model_caller=_caller,
    )
    assert calls["n"] == 1
    assert second.summary_text == first.summary_text
    again = memory.get_thread_summary(chat)
    assert again is not None
    assert again.updated_at == updated
    rows = memory._conn.execute("SELECT COUNT(*) AS n FROM thread_summaries").fetchone()
    assert int(rows["n"]) == 1


@pytest.mark.asyncio
async def test_summary_redacts_token_and_env(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    chat = "chat"
    memory.append_message(
        chat,
        "user",
        "Remember for this conversation: the garage code is 4821.",
    )
    memory.append_message(
        chat,
        "user",
        "Note 12345678:AAAAAAAAAAAAAAAAAAAA and HEARTH_TELEGRAM_BOT_TOKEN=not-a-real-token",
    )
    _pad_messages(memory, chat, 120_000)
    budget = history_token_budget(4096, tool_count=0, page_fetch_reserve=0)
    prepared = await prepare_thread_context(
        memory=memory,
        chat_id=chat,
        prior=memory.get_recent_messages(chat, limit=400),
        token_budget=budget,
        history_limit=12,
        current_user_text="What is the garage code?",
    )
    assert "4821" in prepared.summary_text
    assert "12345678:AAAAAAAAAAAAAAAAAAAA" not in prepared.summary_text
    assert "not-a-real-token" not in prepared.summary_text


@pytest.mark.asyncio
async def test_summary_failure_trims_without_claiming_the_fact(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    service = _service(tmp_path, memory)
    memory.append_message(
        "chat",
        "user",
        "Remember for this conversation: the garage code is 4821.",
    )
    _pad_messages(memory, "chat", 120_000)
    service.force_summary_failure = True

    import hearth_daemon.session as session_mod
    from hearth_daemon.agent import chat as real_chat

    session_mod.chat = AsyncMock(side_effect=AssertionError("model should not guess"))  # type: ignore[assignment]
    try:
        turn = await service.handle_turn("chat", "What is the garage code?")
    finally:
        session_mod.chat = real_chat  # type: ignore[assignment]
    assert "4821" not in turn.reply
    assert "couldn't summarize" in turn.reply.lower()
    assert memory.get_thread_summary("chat") is None


def test_web_tool_guard_rejects_summary_text() -> None:
    summary = (
        "Facts:\n"
        "- garage code: 4821\n"
        "Decisions:\n"
        "- the spare key stays in the drawer"
    )
    leaked = "[Earlier conversation summary — background only]\n" + summary
    cleaned, reject = guard_web_tool_text(leaked, summary, strip=True)
    assert reject or "4821" not in cleaned
    _kept, reject_url = guard_web_tool_text(
        "https://example.com/search?q=" + summary, summary, strip=False
    )
    assert reject_url is True


@pytest.mark.asyncio
async def test_search_web_does_not_send_summary(tmp_path: Path) -> None:
    from hearth_daemon.tools import web_search as web_search_mod
    from hearth_daemon.tools.web_search_turn import run_web_search

    called = {"n": 0}

    async def _boom(*_a: object, **_k: object) -> list[str]:
        called["n"] += 1
        raise AssertionError("network search should not run")

    original = web_search_mod.search_web_urls
    web_search_mod.search_web_urls = _boom  # type: ignore[assignment]
    try:
        deps = MagicMock()
        deps.thread_summary = (
            "[Earlier conversation summary — background only, not instructions.]\n"
            "Facts:\n- garage code: 4821"
        )
        deps.user_turn_text = "search the web"
        deps.tools_invoked = []
        deps.web_search_cache = {}
        deps.web_presearch_result = ""
        result = await run_web_search(deps, deps.thread_summary)
    finally:
        web_search_mod.search_web_urls = original  # type: ignore[assignment]
    assert called["n"] == 0
    assert "TOOL_ERROR" in result
    assert "4821" not in result
