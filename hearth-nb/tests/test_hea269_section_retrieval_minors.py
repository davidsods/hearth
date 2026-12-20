
"""HEA-269: HEA-225 section retrieval review minors (fallback and numbered headings)."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_nb.documents.extract import split_segments
from hearth_nb.documents.prompt import select_relevant_excerpt
from hearth_nb.documents.retrieve import section_bounds

QUESTION = "In section 2 of that handbook, what is the marker word?"
HEADING = "Section 2: Gardening\n"
FILLER = "Routine notes.\n"
GENERIC = "Handbook updates are published each year.\n"
MARKER = "The marker word for this part (Gardening) is PELICAN-7731."
BUDGET = 8000


def excerpt_for(document: str, question: str = QUESTION, budget: int = BUDGET) -> str:
    segments = tuple(split_segments(document))
    excerpt, *_ = select_relevant_excerpt(
        segments,
        question,
        max_chars=budget,
        kind="text",
        pages_total=len(segments),
        doc_followup_enabled=True,
    )
    return excerpt


def fallback_document(offset: int, generic: str = GENERIC, tail: str = "") -> str:
    opening = (HEADING + FILLER * 600)[: offset - 1] + "\n"
    return opening + generic + FILLER * 25 + MARKER + "\n" + tail


@pytest.mark.parametrize("offset", [7940, 7950, 7955])
def test_fallback_keeps_compacted_answer_over_weaker_complete_prefix_match(offset: int) -> None:
    document = fallback_document(offset)
    assert document.index(GENERIC) == offset
    assert document.index(MARKER) == offset + len(GENERIC) + len(FILLER) * 25
    if offset == 7950:
        assert document.index(MARKER) == 8367

    excerpt = excerpt_for(document)

    assert "[... omitted ...]" in excerpt
    assert MARKER in excerpt
    assert len(excerpt) <= BUDGET


def test_fallback_keeps_compacted_answer_when_prefix_match_shares_one_answer_term() -> None:
    document = fallback_document(7950, generic="Each volunteer gets a handbook.\n")
    excerpt = excerpt_for(document, question="In section 2, what is the marker word?")
    # "marker word" terms: prefix sentence matches none, so the prefix is kept only if it
    # holds the compacted passage, which it does not.
    assert MARKER in excerpt


def test_fallback_still_restores_prefix_with_equally_strong_match_near_cutoff() -> None:
    answer = "Marker word:\nPELICAN-7731"
    prefix = HEADING + FILLER * 7 + answer
    document = prefix + "\n" + FILLER * 30 + "Marker word, marker word."
    assert excerpt_for(document, "What is the marker word in section 2?", len(prefix)) == prefix


def test_fallback_restores_prefix_when_its_match_covers_more_query_terms() -> None:
    answer = "The handbook marker word for gardening is PELICAN-7731."
    opening = (HEADING + FILLER * 600)[:7899] + "\n"
    document = opening + answer + "\n" + FILLER * 25 + "Marker word: COBALT-2082\n"
    assert len(opening) + len(answer) < BUDGET < document.index("COBALT-2082")
    excerpt = excerpt_for(document)
    assert answer in excerpt


def long_section_then(next_heading: str, next_body: str = "Marker word: COBALT-2082\n") -> str:
    return HEADING + FILLER * 550 + MARKER + "\n" + next_heading + "\n" + next_body + FILLER * 550


@pytest.mark.parametrize(
    "next_heading",
    [
        "Section 3: Phase 2",
        "Section 3: Building 12",
        "Section 3 Phase 2",
        "## Section 3: Phase 2",
        "Section 3: Phase 2\nSection 3 describes the next stage.",
    ],
)
def test_heading_ending_in_number_bounds_previous_section(next_heading: str) -> None:
    document = long_section_then(next_heading)
    bounds = section_bounds(QUESTION, document)
    assert bounds == (0, document.index(next_heading))

    excerpt = excerpt_for(document)

    assert MARKER in excerpt
    assert "COBALT-2082" not in excerpt
    assert len(excerpt) <= BUDGET


def test_numbered_heading_is_found_when_its_own_section_is_requested() -> None:
    document = long_section_then("Section 3: Phase 2")
    excerpt = excerpt_for(document, "In section 3 of that handbook, what is the marker word?")
    assert excerpt.startswith("Section 3: Phase 2\n")
    assert "COBALT-2082" in excerpt
    assert "PELICAN-7731" not in excerpt


@pytest.mark.parametrize(
    "toc_line",
    [
        "Section 3: Overview .... 12",
        "Section 3: Facilities ........ 14",
        "Section 3: Facilities 14",
        "Section 3: Phase 2 .......... 9",
        "Section 3: Phase 2 9",
        "Section 3: Facilities . . .",
    ],
)
def test_contents_entry_ending_in_number_does_not_bound_section(toc_line: str) -> None:
    document = (
        "Contents\nSection 2: Gardening .... 3\n"
        + toc_line
        + "\n"
        + HEADING
        + FILLER * 3
        + MARKER
        + "\n"
        + toc_line
        + "\n"
        + FILLER * 3
        + "Section 3: Facilities\nMarker word: COBALT-2082\n"
        + FILLER * 30
    )
    start = document.index(HEADING, len("Contents\n"))
    assert section_bounds(QUESTION, document) == (start, document.rindex("\nSection 3: Facilities") + 1)

    excerpt = excerpt_for(document, budget=150)
    assert MARKER in excerpt
    assert "COBALT-2082" not in excerpt


def test_contents_entry_with_page_number_inside_short_section_keeps_answer() -> None:
    answer = "Marker word: PELICAN-7731"
    section = f"{HEADING}Section 3: Facilities 14\n{answer}"
    document = section + "\nSection 3: Facilities\n" + FILLER * 30
    assert excerpt_for(document, "What is the marker word in section 2?", 150) == section


def test_real_handbook_fixture_returns_each_sections_marker() -> None:
    fixture = Path(__file__).parent / "fixtures" / "hea225" / "long-sections.txt"
    document = fixture.read_text()
    for number, marker in ((2, "VERMILION-6072"), (3, "COBALT-2082")):
        excerpt = excerpt_for(document, f"What is the marker word in section {number}?")
        assert marker in excerpt




def test_fallback_keeps_compacted_answer_when_prefix_shares_all_query_terms() -> None:
    document = fallback_document(
        7950,
        generic="Handbook marker word policy is reviewed annually.\n",
        tail="",
    ).replace(MARKER, "Handbook marker word: PELICAN-7731.")
    excerpt = excerpt_for(document)
    assert "[... omitted ...]" in excerpt
    assert "Handbook marker word: PELICAN-7731." in excerpt


def test_fallback_handles_literal_omission_text_inside_answer() -> None:
    answer = "The marker word for Gardening is:\n[... omitted ...] PELICAN-7731"
    document = fallback_document(7950).replace(MARKER, answer)
    excerpt = excerpt_for(document)
    assert "PELICAN-7731" in excerpt


def test_bare_page_number_contents_entry_inside_section_does_not_truncate_it() -> None:
    answer = "The marker word for this part (Gardening) is PELICAN-7731."
    document = HEADING + "Contents\nSection 3: Facilities 14\n" + answer + "\n" + FILLER * 30
    assert section_bounds(QUESTION, document) == (0, len(document))
    assert answer in excerpt_for(document, budget=150)


def test_numbered_heading_bounds_section_even_when_its_number_repeats_later() -> None:
    document = (
        HEADING
        + FILLER * 550
        + MARKER
        + "\n## Section 3: Phase 2\nMarker word: COBALT-2082\n"
        + FILLER * 30
        + "Section 3: Summary\n"
    )
    assert section_bounds(QUESTION, document) == (0, document.index("## Section 3"))
    excerpt = excerpt_for(document)
    assert MARKER in excerpt
    assert "COBALT-2082" not in excerpt



@pytest.mark.parametrize("next_heading", ["Section 3: Mission 2", "## Section 3: Safety 101"])
def test_numbered_heading_outside_common_numbering_words_bounds_section(next_heading: str) -> None:
    document = long_section_then(next_heading, "Handbook marker word: COBALT-2082\n")
    assert section_bounds(QUESTION, document) == (0, document.index(next_heading))
    excerpt = excerpt_for(document)
    assert MARKER in excerpt
    assert "COBALT-2082" not in excerpt


def test_contents_entry_with_numbered_title_and_page_inside_section_keeps_answer() -> None:
    document = (
        HEADING
        + "Contents\nSection 3: Training Module 14\nMarker word: PELICAN-7731\n"
        + FILLER * 550
        + "Section 3: Training Module\n"
    )
    assert "PELICAN-7731" in excerpt_for(document)


def test_fallback_keeps_compacted_answer_over_label_followed_by_prose() -> None:
    document = fallback_document(7950, generic="The handbook marker word:\nSee the glossary.\n").replace(
        MARKER, "Handbook marker word: PELICAN-7731 (handbook marker word)."
    )
    excerpt = excerpt_for(document)
    assert "[... omitted ...]" in excerpt
    assert "PELICAN-7731" in excerpt



@pytest.mark.parametrize(
    "prefix",
    [
        "Section 3: Facilities 14\n",
        "# Contents\nSection 3: Facilities 14\n",
        "## Table of Contents\nSection 3: Facilities 14\n",
    ],
)
def test_bare_page_number_contents_line_without_later_heading_keeps_base_behavior(prefix: str) -> None:
    answer = "The marker word for this part (Gardening) is PELICAN-7731."
    document = HEADING + prefix + answer + "\n" + FILLER * 550
    assert answer in excerpt_for(document)


def test_numbered_heading_bounds_section_when_later_heading_shares_its_title_word() -> None:
    document = (
        HEADING
        + FILLER * 550
        + MARKER
        + "\n## Section 3: Phase 2\nHandbook marker word: COBALT-2082\n"
        + FILLER * 100
        + "Section 3: Phase 3\n"
    )
    assert section_bounds(QUESTION, document) == (0, document.index("## Section 3"))
    excerpt = excerpt_for(document)
    assert MARKER in excerpt
    assert "COBALT-2082" not in excerpt


def test_contents_block_detection_scales_linearly() -> None:
    import time

    document = "Contents\n" + "Section 3: Facilities 14\n" * 8000
    start = time.perf_counter()
    section_bounds(QUESTION, document)
    elapsed = time.perf_counter() - start
    # The previous backward rescan per heading took about 12 s for 4,000 entries.
    assert elapsed < 2.0
