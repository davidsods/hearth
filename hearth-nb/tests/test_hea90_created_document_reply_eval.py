"""Twin tests for evals/features/hea90-created-document-reply.yaml (HEA-90)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
import yaml
from nanobot.bus.events import InboundMessage

from hearth_nb.documents import draft_turn
from hearth_nb.documents.draft import DOCUMENT_FLAG, DraftDecision

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals/features/hea90-created-document-reply.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", _CASES, ids=lambda case: case["name"])
def test_creation_reply_names_the_document(monkeypatch, tmp_path, case) -> None:
    meta = case["metadata"]
    assert meta["flag"] == DOCUMENT_FLAG
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv(DOCUMENT_FLAG, "1")
    decision = DraftDecision.model_validate({
        "action": "create",
        "document": {"title": meta["document_title"], "format": meta["document_format"],
                     "content_markdown": "First milestone."},
    })
    monkeypatch.setattr(draft_turn, "draft_document", AsyncMock(return_value=decision))
    upload = AsyncMock()
    channel = NS(_require_app=lambda: NS(bot=NS(send_document=upload)))
    settings = NS(data_dir=tmp_path, ollama_num_ctx=4096,
                  thread_history_enabled=False, tracing_enabled=False)
    message = InboundMessage(channel="telegram", sender_id="42", chat_id="42",
                             content=case["inputs"]["prompt"], metadata={"message_id": 1})

    reply = asyncio.run(draft_turn.deliver_draft(
        settings, channel, message, "42", NS(finalized=False)))

    assert reply == ""
    [path] = tmp_path.glob(f"Hearth/Documents/*/*.{meta['document_format']}")
    upload.assert_awaited_once()
    assert upload.await_args.kwargs["caption"] == meta["mock_reply"] == f"Created {path.name}."
