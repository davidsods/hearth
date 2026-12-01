"""iMessage inbox JSONL reader."""

from __future__ import annotations

from pathlib import Path

from hearth_daemon.channels import imessage_macos


def test_read_inbox_jsonl(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox.jsonl"
    inbox.write_text(
        '{"sender_id": "+1", "text": "a"}\n'
        '{"bad json\n',
        encoding="utf-8",
    )
    messages, cursor = imessage_macos.read_inbox_jsonl(inbox, after_line=0)
    assert len(messages) == 1
    assert messages[0]["sender_id"] == "+1"
    assert cursor == 2

    more, cursor2 = imessage_macos.read_inbox_jsonl(inbox, after_line=cursor)
    assert more == []
    assert cursor2 == 2