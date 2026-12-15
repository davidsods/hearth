"""HEA-225 regression for numbered sections in long stored documents."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb import app
from hearth_nb.app import load_settings
from hearth_nb.context_budget import document_excerpt_char_budget
from hearth_nb.document_memory import document_memory_store
from hearth_nb.document_turn import document_view_for_chat_turn
from hearth_nb.documents.extract import split_segments
from hearth_nb.documents.ingest import ingest_inbound_document
from hearth_nb.documents.pipeline import deliver_inbound_document_turn
from hearth_nb.documents.prompt import (
    DocumentView,
    excerpt_from_rendered_document,
    select_relevant_excerpt,
    select_window,
)
from hearth_nb.documents.types import InboundDocument
from hearth_nb.turn_policy import route_turn

_FIXTURE = Path(__file__).parent / "fixtures" / "hea225" / "long-sections.txt"


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> app.HearthSettings:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_OLLAMA_NUM_CTX", "8192")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_DOC_FOLLOWUP_ENABLED", "1")
    return load_settings()


@pytest.fixture
def inbound_document(tmp_path: Path) -> InboundDocument:
    path = tmp_path / _FIXTURE.name
    path.write_bytes(_FIXTURE.read_bytes())
    return InboundDocument(filename=path.name, file_key="long-sections", path=path)


@pytest.mark.parametrize(
    ("flag_enabled", "question", "section", "marker", "start_segment"),
    [
        (True, "What is the marker word in section 2?", 2, "VERMILION-6072", 2),
        (True, "Which marker word is in section 3?", 3, "COBALT-2082", 6),
        (False, "What is the marker word in section 2?", 1, "ORCHID-4011", 0),
    ],
)
def test_numbered_section_followup_uses_stored_document(
    settings: app.HearthSettings,
    inbound_document: InboundDocument,
    monkeypatch: pytest.MonkeyPatch,
    flag_enabled: bool,
    question: str,
    section: int,
    marker: str,
    start_segment: int,
) -> None:
    if not flag_enabled:
        monkeypatch.setenv("HEARTH_NB_DOC_FOLLOWUP_ENABLED", "0")
        settings = load_settings()
    memory = document_memory_store(settings.data_dir)
    chat_id = "hea225"

    outcome = asyncio.run(
        ingest_inbound_document(
            settings,
            memory,
            chat_id,
            "Please summarize this document.",
            inbound_document,
        )
    )
    assert outcome.ok
    stored = memory.get_thread_document(chat_id)
    assert stored is not None
    assert len(stored.segments) == 13

    view, _ = document_view_for_chat_turn(
        question, settings=settings, chat_id=chat_id, turn_route=route_turn(question)
    )

    assert view is not None
    assert view.read_was_partial
    assert view.start_segment == start_segment
    excerpt = excerpt_from_rendered_document(view.model_text)
    assert excerpt.startswith(f"Section {section}: Inventory notes\nMarker word: {marker}")
    assert len(excerpt) <= document_excerpt_char_budget(settings.ollama_num_ctx)
    updated = memory.get_thread_document(chat_id)
    assert updated is not None
    assert (updated.last_segment_start, updated.last_segment_end) == (
        view.start_segment,
        view.end_segment,
    )


def test_numbered_section_in_upload_caption(
    settings: app.HearthSettings,
    inbound_document: InboundDocument,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_chat(
        _question: str, *, inbound_document_view: DocumentView, **_: object
    ) -> str:
        return inbound_document_view.excerpt.splitlines()[1]

    monkeypatch.setattr(app, "chat", fake_chat)
    reply = asyncio.run(
        deliver_inbound_document_turn(
            settings, "hea225", "What is the marker word in section 2?", inbound_document
        )
    )
    assert "VERMILION-6072" in reply


@pytest.mark.parametrize(
    "question", ["What is the deadline?", "What is the deadline in section 9?"]
)
def test_document_section_retrieval_preserves_ranking_without_a_heading(question: str) -> None:
    pages = (
        "Section 1: Overview\n" + "Introduction. " * 50,
        "Section 2: Schedule\nThe deadline is 15 April.\n" + "Milestones. " * 50,
    )
    legacy = select_relevant_excerpt(pages, question, max_chars=256, kind="pdf", pages_total=2)
    targeted = select_relevant_excerpt(
        pages, question, max_chars=256, kind="pdf", pages_total=2, doc_followup_enabled=True
    )
    assert targeted == legacy
    assert "15 April" in targeted[0]


@pytest.fixture
def long_handbook() -> tuple[str, ...]:
    sections = ["Section 1: Membership\nAnnual dues are $25."]
    for number, title, marker in (
        (2, "Gardening", "PELICAN-7731"),
        (3, "Facilities", "COBALT-2082"),
        (4, "Events", "MAGENTA-4890"),
    ):
        opening = f"Section {number}: {title}\n"
        filler = f"(para {number}.0) Routine handbook information for volunteers.\n"
        answer = f"The marker word for this part ({title}) is {marker}.\n"
        sections.append(opening + filler * 150 + answer + filler * 120)
    return tuple(split_segments("\n\n".join(sections)))


@pytest.mark.parametrize(
    ("number", "title", "marker"),
    [(2, "Gardening", "PELICAN-7731"), (3, "Facilities", "COBALT-2082")],
)
def test_long_document_section_keeps_late_marker(
    long_handbook: tuple[str, ...], number: int, title: str, marker: str
) -> None:
    budget = 8000
    heading = f"Section {number}: {title}"
    document = "".join(long_handbook)
    assert document.index(marker) - document.index(heading) > budget

    excerpt, label, _start, end, shortened = select_relevant_excerpt(
        long_handbook,
        f"In section {number} of that handbook, what is the marker word?",
        max_chars=budget,
        kind="text",
        pages_total=len(long_handbook),
        doc_followup_enabled=True,
    )

    assert excerpt.startswith(heading + "\n")
    assert f"The marker word for this part ({title}) is {marker}." in excerpt
    assert excerpt.count("Section ") == 1
    assert "[... omitted ...]" in excerpt
    assert len(excerpt) <= budget
    assert marker in "".join(long_handbook[:end])
    assert shortened
    assert label.endswith("(shortened to fit)")


def test_document_section_that_fits_is_preserved_in_full(long_handbook: tuple[str, ...]) -> None:
    excerpt, *_ = select_relevant_excerpt(
        long_handbook,
        "In section 1 of that handbook, what are the annual dues?",
        max_chars=8000,
        kind="text",
        pages_total=len(long_handbook),
        doc_followup_enabled=True,
    )
    assert excerpt == "Section 1: Membership\nAnnual dues are $25."


@pytest.mark.parametrize(
    "intervening_line",
    [
        "Section 2.1: Access",
        "Section 3 describes the weekly sign-up process.",
        "Section 3: Facilities ........ 14",
        "Section 3: Facilities 14",
        "Section 3: Facilities . . .",
    ],
)
def test_document_section_keeps_answer_after_non_heading(intervening_line: str) -> None:
    answer = "Marker word: PELICAN-7731"
    section = f"Section 2: Gardening\n{intervening_line}\n{answer}"
    document = section + "\nSection 3: Facilities\n" + "Routine notes.\n" * 30
    excerpt, *_ = select_relevant_excerpt(
        tuple(split_segments(document, size=100)),
        "What is the marker word in section 2?",
        max_chars=150,
        kind="text",
        pages_total=0,
        doc_followup_enabled=True,
    )

    assert excerpt == section


def test_document_section_excludes_match_from_next_section() -> None:
    section = "Section 2: Gardening\nRoutine notes."
    document = section + "\nSection 3: Facilities\nMarker word:\nCOBALT-2082\n"
    document += "Routine notes.\n" * 30
    excerpt, *_ = select_relevant_excerpt(
        tuple(split_segments(document, size=100)),
        "What is the marker word in section 2?",
        max_chars=150,
        kind="text",
        pages_total=0,
        doc_followup_enabled=True,
    )

    assert excerpt == section


def test_compacted_document_section_survives_clipped_query_match() -> None:
    budget = 8000
    heading = "Section 2: Gardening\n"
    filler = "Routine notes.\n"
    prefix = (heading + filler * (budget // len(filler)))[: budget - 11] + "\n"
    answer = "The marker word for this part (Gardening) is PELICAN-7731."
    document = prefix + "Handbook updates are published each year.\n" + answer
    assert document[:budget].endswith("Handbook u")

    excerpt, *_ = select_relevant_excerpt(
        tuple(split_segments(document, size=4000)),
        "In section 2 of that handbook, what is the marker word?",
        max_chars=budget,
        kind="text",
        pages_total=0,
        doc_followup_enabled=True,
    )

    assert "[... omitted ...]" in excerpt
    assert answer in excerpt
    assert len(excerpt) <= budget


def test_compacted_document_section_keeps_main_match_near_cutoff() -> None:
    answer = "Marker word:\nPELICAN-7731"
    prefix = "Section 2: Gardening\n" + "Routine notes.\n" * 7 + answer
    document = prefix + "\n" + "Routine notes.\n" * 30 + "Marker word, marker word."
    budget = len(prefix)
    excerpt, *_ = select_relevant_excerpt(
        tuple(split_segments(document, size=100)),
        "What is the marker word in section 2?",
        max_chars=budget,
        kind="text",
        pages_total=0,
        doc_followup_enabled=True,
    )

    assert excerpt == prefix


@pytest.mark.parametrize("label", ["Marker word:\n", "Marker word:\n\n", "Marker word\n"])
def test_compacted_document_section_keeps_value_on_next_line(label: str) -> None:
    answer = f"{label}PELICAN-7731"
    document = (
        "Section 2: Gardening\n"
        + "Routine notes.\n" * 30
        + answer
        + "\nSection 3: Facilities\nMarker word: COBALT-2082"
    )
    excerpt, *_ = select_relevant_excerpt(
        tuple(split_segments(document, size=100)),
        "What is the marker word in section 2?",
        max_chars=150,
        kind="text",
        pages_total=0,
        doc_followup_enabled=True,
    )

    assert "[... omitted ...]" in excerpt
    assert answer in excerpt
    assert "COBALT-2082" not in excerpt
    assert len(excerpt) <= 150


def test_pdf_section_keeps_contiguous_pages_and_next_part_cursor() -> None:
    pages = (
        "Section 2: Gardening\n" + "First page notes. " * 4,
        "Middle page notes. " * 4,
        "The marker word is PELICAN-7731.\nSection 3: Facilities",
    )
    excerpt, label, start, end, shortened = select_relevant_excerpt(
        pages,
        "What is the marker word in section 2?",
        max_chars=100,
        kind="pdf",
        pages_total=len(pages),
        doc_followup_enabled=True,
    )

    assert excerpt == "\n\n".join(pages)[:100].rstrip()
    assert (start, end, shortened) == (0, 2, True)
    assert label == "pages 1-2 of 3 (shortened to fit)"
    next_excerpt, *_ = select_window(
        pages, start=end, max_chars=100, kind="pdf", pages_total=len(pages)
    )
    assert next_excerpt == pages[2]
