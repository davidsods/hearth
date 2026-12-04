"""Outbound Telegram replies survive transient connect failures (PIP-54)."""

from __future__ import annotations

import pytest
from telegram.error import NetworkError, TimedOut

import hearth_daemon.channels.telegram_adapter as tg


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tg, "_SEND_BACKOFF_SEC", (0.0, 0.0, 0.0))


@pytest.mark.asyncio
async def test_send_retries_connect_error_then_succeeds() -> None:
    calls: list[int] = []

    async def send() -> None:
        calls.append(1)
        if len(calls) < 3:
            raise NetworkError("httpx.ConnectError: ")

    await tg.send_with_retry(send)
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_send_does_not_retry_timeout() -> None:
    calls: list[int] = []

    async def send() -> None:
        calls.append(1)
        raise TimedOut()

    with pytest.raises(TimedOut):
        await tg.send_with_retry(send)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_send_gives_up_after_max_attempts() -> None:
    calls: list[int] = []

    async def send() -> None:
        calls.append(1)
        raise NetworkError("down")

    with pytest.raises(NetworkError):
        await tg.send_with_retry(send)
    assert len(calls) == 4
