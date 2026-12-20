from hearth_nb.lists.runtime import get_lists_store

import pytest
from test_hea235_meal_planning import _chat, _output, model
from hearth_nb.meal_planning import _recipe_lines


def _groceries():
    return get_lists_store().items_for_list(chat_id="hearth-nb", list_name="groceries")[0]


def test_inline_recipe_keeps_slices_of_a_food_as_an_ingredient(model):
    model.chat.return_value = _output([], [["2", "", "eggs"], ["2", "slices", "bread"], ["1", "tbsp", "butter"]])

    reply = _chat("Turn this recipe into a grocery list: Toast. 2 eggs, 2 slices bread, 1 tbsp butter.")

    assert "Added 3" in reply
    assert _groceries() == ["2 eggs", "2 slices bread", "1 tbsp butter"]


def test_multiline_recipe_keeps_adjective_cut_descriptor_with_ingredient(model):
    model.chat.return_value = _output([], [["1", "lb", "potatoes, 2 large chunks"], ["2", "", "eggs"]])

    reply = _chat("Turn this recipe into a grocery list:\nSoup\n1 lb potatoes, 2 large chunks\n2 eggs")

    assert "Added 2" in reply
    assert _groceries() == ["1 lb potatoes, 2 large chunks", "2 eggs"]


def test_inline_recipe_does_not_save_a_partial_spaced_thousands_quantity(model):
    model.chat.side_effect = [
        _output([], [["500", "g", "sugar"]]),
        _output([], [["500", "g", "sugar"]]),
        _output([], [["1", "cup", "flour"], ["2", "", "eggs"]]),
    ]

    reply = _chat("Turn this recipe into a grocery list: 1, 500 g sugar")

    assert "couldn't read" in reply
    assert _groceries() == []
    reply = _chat("Turn this recipe into a grocery list: 1 cup flour, 1, 500 g sugar")

    assert "couldn't read" in reply
    assert _groceries() == []
    reply = _chat("Turn this recipe into a grocery list: 1 cup flour, 1, 500 g sugar, 2 eggs")

    assert "Added 2" in reply and "Not added" in reply and "1, 500 g sugar" in reply
    assert _groceries() == ["1 cup flour", "2 eggs"]


def test_recipe_line_splitting_for_review_minors():
    assert _recipe_lines("Toast. 2 eggs, 2 slices bread, 1 tbsp butter.") == [
        " 2 eggs", " 2 slices bread", " 1 tbsp butter",
    ]
    assert _recipe_lines("Soup\n1 lb potatoes, 2 large chunks\n2 eggs") == [
        "Soup", "1 lb potatoes, 2 large chunks", "2 eggs",
    ]
    assert _recipe_lines("1 cup flour, 1, 500 g sugar") == ["1 cup flour", " 1, 500 g sugar"]
    # Cut notes without a food still stay attached to the previous ingredient.
    assert _recipe_lines("1 lb potatoes, 2 thick slices, 2 eggs") == ["1 lb potatoes, 2 thick slices", " 2 eggs"]


@pytest.mark.parametrize("recipe, amount, unit, name", [
    ("1 lb carrots, 2 inches long, 2 eggs", "1", "lb", "carrots, 2 inches long"),
    ("Soup\n1 lb carrots, 2 inches long\n2 eggs", "1", "lb", "carrots, 2 inches long"),
    (
        "1 lb potatoes, 2-inch pieces (roughly chopped), 2 eggs",
        "1", "lb", "potatoes, 2-inch pieces (roughly chopped)",
    ),
    ("1 lb carrots, 2 inches in length, 2 eggs", "1", "lb", "carrots, 2 inches in length"),
    (
        "1 lb carrots, 2-inch pieces cut on the diagonal, 2 eggs",
        "1", "lb", "carrots, 2-inch pieces cut on the diagonal",
    ),
    (
        "1 lb carrots, 2 inches long and 1 inch wide, 2 eggs",
        "1", "lb", "carrots, 2 inches long and 1 inch wide",
    ),
])
def test_cut_notes_with_trailing_size_words_or_parentheses_stay_attached(model, recipe, amount, unit, name):
    model.chat.return_value = _output([], [[amount, unit, name], ["2", "", "eggs"]])

    reply = _chat(f"Turn this recipe into a grocery list: {recipe}")

    assert "Added 2" in reply
    assert _groceries() == [f"{amount} {unit} {name}", "2 eggs"]


def test_list_comma_after_name_ending_in_digits_still_splits(model):
    model.chat.return_value = _output([], [["1", "cup", "flour type 00"], ["500", "g", "sugar"], ["2", "", "eggs"]])

    reply = _chat("Turn this recipe into a grocery list: 1 cup flour type 00, 500 g sugar, 2 eggs")

    assert "Added 3" in reply
    assert _groceries() == ["1 cup flour type 00", "500 g sugar", "2 eggs"]
