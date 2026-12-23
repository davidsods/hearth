"""HEA-391: contents list without a Contents header must not be read as headings."""

from __future__ import annotations

from hearth_nb.documents.retrieve import section_bounds

BODY = "Section 3: Overview and scope\nThe overview text mentions the marker PELICAN-1.\n\nSection 4: Costs\nCosts.\n"


def _slice(doc: str, query: str) -> str:
    bounds = section_bounds(query, doc)
    assert bounds is not None
    return doc[bounds[0] : bounds[1]]


def test_headerless_toc_run_is_skipped():
    toc = "Section 1: Intro 3\nSection 2: Scope 7\nSection 3: Overview 12\nSection 4: Costs 20\n\n"
    chunk = _slice(toc + BODY, "what does section 3 say?")
    assert "PELICAN-1" in chunk
    assert "Overview 12" not in chunk


def test_headerless_toc_with_blank_lines_between_entries():
    toc = "Section 1: Intro 3\n\nSection 2: Scope 7\n\nSection 3: Overview 12\n\n"
    chunk = _slice(toc + BODY, "section 3?")
    assert chunk.startswith("Section 3: Overview and scope\n")


def test_outline_of_numbered_titles_stays_headings():
    doc = "Section 1: Phase 1\nSection 2: Phase 2\nSection 3: Phase 3\nText for three.\n"
    chunk = _slice(doc, "section 3?")
    assert chunk.startswith("Section 3: Phase 3")


def test_single_numbered_title_is_still_a_heading():
    doc = "Section 3: Overview 12\nProse about the twelfth overview.\nSection 4: Costs\nx\n"
    chunk = _slice(doc, "section 3?")
    assert chunk.startswith("Section 3: Overview 12")
    assert "Prose" in chunk


def test_headings_with_prose_between_are_not_a_run():
    doc = (
        "Section 1: Alpha 2\nprose\nSection 2: Beta 5\nprose\nSection 3: Gamma 9\nprose three\n"
    )
    chunk = _slice(doc, "section 3?")
    assert "prose three" in chunk
    assert chunk.startswith("Section 3: Gamma 9")


def test_nonincreasing_numbers_break_the_run():
    doc = "Section 1: Alpha 9\nSection 2: Beta 5\nSection 3: Gamma 2\nbody three\n"
    chunk = _slice(doc, "section 3?")
    assert chunk.startswith("Section 3: Gamma 2")
