"""HEA-221: the Telegram eval entry builds a plain-text update without crashing.

`run_eval_telegram_turn` used `chat_id = chat_id` inside a class body, which raises
NameError, so every `channel: telegram` eval case without a document failed before
reaching the agent (for example reliability-sheets hea221_csv_sum_via_tool).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("hearth_nb_dev")

from hearth_nb_dev.eval import telegram_entry  # noqa: E402


def test_text_turn_builds_update_with_eval_chat_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[Any] = []

    @contextmanager
    def _fake_home(_work_dir: Any):
        yield

    class _Bus:
        class inbound:  # noqa: N801
            @staticmethod
            def empty() -> bool:
                return True

    class _Channel:
        bus = _Bus()

    @asynccontextmanager
    async def _fake_channel(_settings: Any, *, outbound_message_id: int | None = None):
        yield _Channel(), object(), []

    async def _fake_accept(_channel: Any, update: Any) -> None:
        seen.append(update)

    import hearth_nb.channels.telegram as tg

    monkeypatch.setattr(telegram_entry, "_eval_telegram_home", _fake_home)
    monkeypatch.setattr(telegram_entry, "_capturing_channel", _fake_channel)
    monkeypatch.setattr(tg, "accept_telegram_update", _fake_accept)

    reply = asyncio.run(
        telegram_entry.run_eval_telegram_turn(
            object(),
            tmp_path,
            prompt="What is the total of the sales column?",
            inbound_document=None,
            prior_messages=None,
        )
    )

    assert reply == ""
    assert len(seen) == 1
    message = seen[0].message
    assert message.chat_id == telegram_entry._EVAL_TG_CHAT_ID
    assert message.chat.id == telegram_entry._EVAL_TG_CHAT_ID
    assert message.text == "What is the total of the sales column?"
    assert seen[0].effective_user.id == telegram_entry._EVAL_TG_CHAT_ID
