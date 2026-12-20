"""HEA-408: prefer the answer over repeated references in section excerpts."""

import pytest

from hearth_nb.documents.prompt import select_relevant_excerpt
from hearth_nb.documents.retrieve import section_passage_rank_keys


def excerpt(early: str, late: str) -> str:
    section = "Section 2: Gardening\n" + early + "\n" + "Routine notes.\n" * 25 + late
    text, *_ = select_relevant_excerpt(
        (section,),
        "What is the marker word in section 2?",
        max_chars=150,
        kind="text",
        pages_total=0,
        doc_followup_enabled=True,
    )
    return text


@pytest.mark.parametrize("separator", [" is ", ": ", " = "])
def test_repeated_pointer_does_not_displace_answer(separator: str) -> None:
    pointer = "For the marker word, see FAQ-12 for marker word policy in the handbook."
    answer = f"The marker word{separator}PELICAN-7731."
    assert answer in excerpt(pointer, answer)
    assert answer in excerpt(answer, pointer)


def test_short_check_reference_does_not_displace_earlier_answer() -> None:
    answer = "The marker word is Pelican."
    assert answer in excerpt(answer, "For the marker word, check FAQ-12.")


def test_repetition_cannot_win_over_long_answer() -> None:
    pointer = "For the marker word, see FAQ-12 for marker word policy in the handbook."
    answer = "The marker word is PELICAN-7731 for the gardening training handout and printed workshop notes."
    assert answer in excerpt(pointer, answer)


def test_equal_definition_scores_keep_document_order() -> None:
    first, second = "The marker word is Pelican.", "The marker word is Leopard."
    assert second not in excerpt(first, second)
    assert first not in excerpt(second, first)


@pytest.mark.parametrize(
    "line", ["Status: marker word guidelines.", "For the marker word: see FAQ-12.", "Marker word:", "Marker word = …"]
)
def test_indirect_mentions_and_empty_values_get_no_boost(line: str) -> None:
    assert section_passage_rank_keys("marker word", [line])[0][0] is False
