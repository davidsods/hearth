"""Regression coverage for full and partial document reply labels."""

import asyncio
from pathlib import Path

import pytest

from document_fixtures import write_pptx
from hearth_nb.app import load_settings
from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.ingest import ingest_inbound_document
from hearth_nb.documents.prompt import (
    compose_document_reply,
    document_read_was_partial,
    prepare_document_view,
    select_window,
)
from hearth_nb.documents.types import InboundDocument


@pytest.mark.parametrize(
    ("kind", "segments", "max_chars", "expected_label", "expected_partial"),
    [
        pytest.param(
            "pptx",
            ("--- Slide 1 ---\nProject plan\n--- Slide 2 ---\nLaunch date is March 9.",),
            100,
            "the full text",
            False,
            id="two-slides-in-one-segment",
        ),
        pytest.param(
            "pptx",
            ("Slide 1: " + "A" * 20, "Slide 2: " + "B" * 20),
            32,
            "part 1 of 2",
            True,
            id="one-of-two-segments",
        ),
        pytest.param(
            "pptx",
            ("A" * 64,),
            32,
            "the first 32 characters of 64",
            True,
            id="shortened-office-segment",
        ),
        pytest.param("pdf", ("First page",), 100, "page 1 of 2", True, id="missing-pdf-page"),
    ],
)
def test_document_reply_label(
    kind: str,
    segments: tuple[str, ...],
    max_chars: int,
    expected_label: str,
    expected_partial: bool,
) -> None:
    pages_total = 2
    _, label, start, end, shortened = select_window(
        segments, start=0, max_chars=max_chars, kind=kind, pages_total=pages_total
    )
    partial = document_read_was_partial(
        kind=kind,
        part_label=label,
        start_segment=start,
        end_segment=end,
        segment_count=len(segments),
        pages_total=pages_total,
        shortened=shortened,
    )
    filename = f"plan.{kind}"
    reply = compose_document_reply(
        filename=filename,
        part_label_text=label,
        model_reply="Here is the document summary.",
        kept=False,
        at_end=False,
        read_was_partial=partial,
    )

    assert reply.startswith(f"I read {filename} ({expected_label}).")
    warning = "I only had part of this file available for that answer."
    assert (warning in reply) is expected_partial


@pytest.mark.parametrize("storage_cap", [32, 64])
def test_storage_capped_office_reply_stays_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, storage_cap: int
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_DOCUMENT_MAX_STORED_CHARS", str(storage_cap))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    settings = load_settings()
    memory = document_memory_store(settings.data_dir)
    path = tmp_path / "plan.pptx"
    write_pptx(path, ["Project plan", "Launch details: " + "A" * 80])
    question = "What is the project plan?"

    outcome = asyncio.run(
        ingest_inbound_document(
            settings, memory, "chat", question, InboundDocument(path.name, "plan", path)
        )
    )
    assert outcome.ok
    stored = memory.get_thread_document("chat")
    assert stored is not None
    assert stored.pages_total == 2
    assert len(stored.segments) == 1
    assert len(stored.segments[0]) == storage_cap
    assert ("--- Slide 2 ---" in stored.segments[0]) is (storage_cap == 64)

    view = prepare_document_view(memory, "chat", question, num_ctx=4096, just_ingested=True)
    assert view is not None
    assert view.part_label == "part 1 of 1"
    assert view.read_was_partial
    assert not view.shortened
    reply = compose_document_reply(
        filename=view.filename,
        part_label_text=view.part_label,
        model_reply="Here is the document summary.",
        kept=outcome.kept,
        at_end=view.at_end,
        read_was_partial=view.read_was_partial,
    )
    assert "I only had part of this file available for that answer." in reply
