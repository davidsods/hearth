"""Regression coverage for full and partial document reply labels."""

import pytest

from hearth_nb.documents.prompt import (
    compose_document_reply,
    document_read_was_partial,
    select_window,
)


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
