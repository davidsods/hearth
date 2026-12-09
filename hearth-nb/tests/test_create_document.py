import asyncio
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from docx import Document
from nanobot.bus.events import InboundMessage
from pypdf import PdfReader

from hearth_nb.channels import telegram
from hearth_nb.documents import draft_turn
from hearth_nb.documents.draft import DOCUMENT_FLAG, DraftDecision, document_creation_enabled

CASES = json.loads((Path(__file__).parent / "evals/hea90-documents.json").read_text())
MODEL = os.environ.get("HEA90_EVAL_MODEL")


def read_file(path, data):
    if path.suffix == ".docx":
        return "\n".join(p.text for p in Document(io.BytesIO(data)).paragraphs)
    if path.suffix == ".pdf":
        return "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(data)).pages)
    return data.decode()


@pytest.mark.parametrize("prompt,fmt,needle", CASES * 5)
def test_document_roundtrip(monkeypatch, tmp_path, prompt, fmt, needle):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv(DOCUMENT_FLAG, raising=False)
    assert not document_creation_enabled()
    monkeypatch.setenv(DOCUMENT_FLAG, "1")
    uploads = []

    async def upload(*, chat_id, document, caption, **_):
        assert chat_id == 42
        uploads.append((Path(document.name), document.read(), caption))

    channel = NS(_require_app=lambda: NS(bot=NS(send_document=upload)), send=AsyncMock())
    settings = NS(data_dir=tmp_path, ollama_model=MODEL, ollama_base_url="http://127.0.0.1:11434/v1", ollama_num_ctx=4096)

    async def fake_draft(settings, request):
        old = request["last_document"]
        content = "## Risk review" if old else f"# {needle}\n\nFirst milestone."
        return DraftDecision.model_validate({
            "action": "append" if old else "create",
            "document": {"title": needle, "format": fmt, "content_markdown": content},
        })

    if not MODEL:
        monkeypatch.setattr(draft_turn, "draft_document", fake_draft)

    async def turn(text, number):
        message = InboundMessage(channel="telegram", sender_id="42", chat_id="42",
                                 content=text, metadata={"message_id": number})
        await telegram._deliver_turn_body(
            channel, settings, "", message, gate=NS(has_pending=lambda _: False),
            chat_id="42", meta=message.metadata, approval_user_id="42",
            integrity_out=[], prior_messages=None,
        )
        channel.send.assert_not_awaited()

    asyncio.run(turn(prompt, 1))
    asyncio.run(turn(prompt, 1))
    asyncio.run(turn(prompt, 2))
    [(path, data, caption)] = uploads
    assert path.name.endswith(f"-v1.{fmt}") and "(v1)" in caption
    assert path.read_bytes() == data and needle in read_file(path, data)
    if fmt == "pdf" and needle == "Maple Library":
        asyncio.run(turn("Add a section titled Risk review. Keep the original plan.", 3))
        path2, data2, caption2 = uploads[-1]
        assert path2.name.endswith("-v2.pdf") and "(v2)" in caption2
        revised = read_file(path2, data2)
        assert revised.startswith(read_file(path, data).strip()) and "Risk review" in revised
        assert path.read_bytes() == data
