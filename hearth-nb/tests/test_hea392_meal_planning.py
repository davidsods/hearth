from hearth_nb.lists.runtime import get_lists_store

import pytest
from test_hea235_meal_planning import _chat, model


def _items():
    return get_lists_store().items_for_list(chat_id="hearth-nb", list_name="groceries")[0]


@pytest.mark.parametrize("recipe, measurement", [
    ("Frosting. 1, 500–2, 000 g sugar, 2 eggs", "1, 500–2, 000 g sugar"),
    ("2 eggs, 950 to 1, 050 g sugar, 1 tbsp butter", "950 to 1, 050 g sugar"),
    ("2 eggs, 1, 500-2000 g sugar, 1 tbsp butter", "1, 500-2000 g sugar"),
])
def test_grouped_range_is_kept_as_quantityless_item(model, recipe, measurement):
    reply = _chat("Turn this recipe into a grocery list: " + recipe)

    model.chat.assert_not_awaited()
    assert "Quantity left off" in reply
    assert measurement in reply
    assert "Not added" not in reply
    expected = ["sugar", "2 eggs"] if recipe.startswith("Frosting") else ["2 eggs", "sugar", "1 tbsp butter"]
    assert _items() == expected


def test_post_title_grouped_quantity_never_saves_truncated_amount(model):
    reply = _chat("Turn this recipe into a grocery list: Frosting. 1, 500 g sugar, 2 eggs, 1 tbsp butter.")

    model.chat.assert_not_awaited()
    assert "Added 2" in reply
    assert "Not added" in reply
    assert "1, 500 g sugar" in reply
    assert _items() == ["2 eggs", "1 tbsp butter"]
