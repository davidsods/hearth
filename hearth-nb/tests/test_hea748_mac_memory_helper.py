"""The offline Mac CLI owns the saved-memory review and deletion contract."""

from pathlib import Path

import pytest
from hearth_nb_dev.eval.index_clear_fixture import run_memory_view_fixture


@pytest.mark.parametrize(("scenario", "message"), [
    ("disabled", "Memory review is off."),
    ("empty", "Hearth hasn't saved anything yet."),
    ("review_and_delete", "Maya: your neighbor"),
])
def test_mac_memory_review_and_confirmed_delete(tmp_path: Path, scenario: str, message: str) -> None:
    assert message in run_memory_view_fixture(tmp_path, scenario)
