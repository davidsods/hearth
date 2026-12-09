"""chat() must not construct a provider before prepare shortcuts succeed."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def chat_env(monkeypatch: pytest.MonkeyPatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)


def test_chat_undo_shortcut_never_constructs_provider(
    chat_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.app import chat

    provider_calls = 0

    def _provider(*args, **kwargs):
        nonlocal provider_calls
        provider_calls += 1
        return MagicMock(aclose=MagicMock(return_value=None))

    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.setattr("hearth_nb.undo_turn.try_undo_turn_reply", lambda *a, **k: "undone")
    monkeypatch.setattr("hearth_nb.app._provider", _provider)

    reply = asyncio.run(chat("undo", chat_id="no-provider-undo"))
    assert "undone" in reply.lower()
    assert provider_calls == 0


def test_chat_provider_construction_failure_clears_prepare_state(
    chat_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb import app

    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    browser_closed = False

    async def _close_browser():
        nonlocal browser_closed
        browser_closed = True

    monkeypatch.setattr(
        "hearth_nb.turn.completion._close_browser_turn_session_if_enabled",
        _close_browser,
    )

    def _boom(*_a, **_k):
        raise RuntimeError("provider init failed")

    monkeypatch.setattr("hearth_nb.app._provider", _boom)

    with pytest.raises(RuntimeError, match="provider init failed"):
        asyncio.run(app.chat("hello world", chat_id="prov-fail"))
    assert browser_closed is True


def test_chat_undo_shortcut_closes_browser_turn(
    chat_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb import app

    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    browser_closed = False

    async def _close_browser():
        nonlocal browser_closed
        browser_closed = True

    monkeypatch.setattr(
        "hearth_nb.turn.completion._close_browser_turn_session_if_enabled",
        _close_browser,
    )
    monkeypatch.setattr("hearth_nb.undo_turn.try_undo_turn_reply", lambda *a, **k: "undone")

    asyncio.run(app.chat("undo", chat_id="undo-browser"))
    assert browser_closed is True


def test_chat_approval_shortcut_never_constructs_provider(
    chat_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.app import chat

    provider_calls = 0

    def _provider(*args, **kwargs):
        nonlocal provider_calls
        provider_calls += 1
        return MagicMock(aclose=MagicMock(return_value=None))

    gate = MagicMock()
    gate.has_pending.return_value = True
    gate.get_pending.return_value = MagicMock(action_type="other")
    gate.handle_user_reply.return_value = "Approval recorded."

    monkeypatch.setattr("hearth_nb.app._provider", _provider)
    reply = asyncio.run(chat("yes", chat_id="c1", approval_gate=gate))
    assert "approval" in reply.lower()
    assert provider_calls == 0