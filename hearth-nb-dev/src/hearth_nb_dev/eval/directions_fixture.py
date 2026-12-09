"""Hermetic directions provider for shared eval cases (HEA-93)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from hearth_nb.directions.runtime import (
    FakeDirectionsProvider,
    reset_directions_backend_for_tests,
    set_directions_backend_for_tests,
)


def apply_directions_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta:
        return False
    if not meta.get("directions_eval_fixture"):
        return False
    set_directions_backend_for_tests(FakeDirectionsProvider())
    return True


def clear_directions_eval_fixture() -> None:
    reset_directions_backend_for_tests()