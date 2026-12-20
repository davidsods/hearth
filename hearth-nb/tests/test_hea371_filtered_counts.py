"""HEA-371: count phrasing and header edge cases on synthetic tables."""

import pytest

from hearth_nb.documents.sheets import (
    TableData,
    count_rows_matching_item,
    infer_sheet_query,
    user_message_requests_sheet_aggregate,
)


@pytest.mark.parametrize("text", [
    "Can you tell me how many max bids are present in the Qty column?",
    "How many senators attended on average?",
    "Use the article. How many gadgets are listed?",
    "Please do not, under any circumstances, count rows",
    "Do not tell me how many rows are listed",
    'Don’t count the gadgets listed in the "Total" column',
])
def test_not_a_sheet_aggregate_does_not_fall_back_to_math(text):
    table = TableData(("Name", "Qty", "Total"), (("gadgets", "10", "25"),))
    assert not user_message_requests_sheet_aggregate(text)
    assert infer_sheet_query(text, table) is None


def test_count_in_later_sentence_is_independent():
    table = TableData(("Name",), (("gadgets",), ("basket",)))
    text = "Skip counting gadgets. How many rows are there?"
    assert user_message_requests_sheet_aggregate(text)
    assert infer_sheet_query(text, table).op == "count"
    assert infer_sheet_query(text, table).match_text is None


def test_count_in_double_quoted_apostrophe_header():
    table = TableData(("Name", "Buyer's Notes"), (("Baskets", "gadgets"), ("gadgets", "none")))
    text = '''How many gadgets are listed in the "Buyer's Notes" column?'''
    assert user_message_requests_sheet_aggregate(text)
    query = infer_sheet_query(text, table)
    assert query is not None and query.op == "count"
    assert query.match_text == "gadgets in Buyer's Notes"
    assert count_rows_matching_item(table, query.match_text) == 1


@pytest.mark.parametrize("headers", [("Name", "Statuses"), ("Title", "Departments")])
def test_plural_key_headers_remain_in_default_search(headers):
    table = TableData(headers, (("Unknown", "gadgets"),))
    assert count_rows_matching_item(table, "gadgets") == 1


@pytest.mark.parametrize(("term", "cell"), [("Coach", "Coaches"), ("Coaches", "Coach")])
def test_coach_plural_matching_is_symmetric(term, cell):
    table = TableData(("Name",), ((cell,),))
    assert count_rows_matching_item(table, term) == 1


def test_boxes_does_not_match_nonword_boxe():
    table = TableData(("Name",), (("Box",), ("Boxe",), ("Boxes",)))
    assert count_rows_matching_item(table, "boxes") == 2


def test_unrelated_negative_count_does_not_hide_later_positive_sum():
    table = TableData(("Name", "Qty"), (("Bolt", "10"),))
    text = 'Do not count rows. Sum the "Qty" column.'
    assert user_message_requests_sheet_aggregate(text)
    assert infer_sheet_query(text, table).op == "sum"


def test_dont_forget_is_not_negation_of_count():
    table = TableData(("Name",), (("Bolt",),))
    text = "Don't forget to count rows."
    assert user_message_requests_sheet_aggregate(text)
    assert infer_sheet_query(text, table).op == "count"
