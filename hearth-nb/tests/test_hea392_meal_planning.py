from hearth_nb.lists.runtime import get_lists_store

import pytest
from test_hea235_meal_planning import _chat, _output, model


def _items():
    return get_lists_store().items_for_list(chat_id="hearth-nb", list_name="groceries")[0]


@pytest.mark.parametrize("recipe, measurement", [
    ("Frosting. 1, 500–2, 000 g sugar, 2 eggs", "1, 500–2, 000 g sugar"),
    ("2 eggs, 950 to 1, 050 g sugar, 1 tbsp butter", "950 to 1, 050 g sugar"),
    ("2 eggs, 1, 500-2000 g sugar, 1 tbsp butter", "1, 500-2000 g sugar"),
])
def test_grouped_range_is_kept_as_quantityless_item(model, recipe, measurement):
    rows = [["", "", "sugar"], ["2", "", "eggs"]]
    if "butter" in recipe:
        rows.append(["1", "tbsp", "butter"])
    model.chat.return_value = _output([], rows)

    reply = _chat("Turn this recipe into a grocery list: " + recipe)

    assert "Quantity left off" in reply
    assert measurement in reply
    assert "Not added" not in reply
    assert _items() == ["sugar", "2 eggs"] + (["1 tbsp butter"] if "butter" in recipe else [])


def test_post_title_grouped_quantity_never_saves_truncated_amount(model):
    model.chat.return_value = _output([], [["2", "", "eggs"], ["1", "tbsp", "butter"]])
    reply = _chat("Turn this recipe into a grocery list: Frosting. 1, 500 g sugar, 2 eggs, 1 tbsp butter.")

    assert "Added 2" in reply
    assert "Not added" in reply
    assert "1, 500 g sugar" in reply
    assert _items() == ["2 eggs", "1 tbsp butter"]
