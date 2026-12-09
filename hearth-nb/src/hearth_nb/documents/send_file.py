"""Send an already-rendered local attachment to the originating Telegram chat."""

from pathlib import Path
from typing import Any


async def send_file(
    bot: Any, chat_id: str, path: Path, *, caption: str = "", thread_id: int | None = None,
) -> None:
    """Propagate delivery errors and leave ambiguous timeouts to the caller."""
    with path.open("rb") as file:
        await bot.send_document(chat_id=int(chat_id), document=file, caption=caption,
                                message_thread_id=thread_id)
