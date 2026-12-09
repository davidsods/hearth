"""Hermetic directions provider for shared eval cases (HEA-93)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from hearth_nb.directions import runtime as _rt
from hearth_nb.directions.runtime import (
    FakeDirectionsProvider,
    reset_directions_backend_for_tests,
    set_directions_backend_for_tests,
)


_orig_home = None


def apply_directions_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta:
        return False
    if not meta.get("directions_eval_fixture"):
        return False
    global _orig_home
    if _orig_home is None:
        _orig_home = _rt.get_saved_home_address
    _rt.get_saved_home_address = lambda: "123 Home St, San Francisco, CA"
    set_directions_backend_for_tests(FakeDirectionsProvider())
    return True


def clear_directions_eval_fixture() -> None:
    global _orig_home
    if _orig_home is not None:
        _rt.get_saved_home_address = _orig_home
        _orig_home = None
    reset_directions_backend_for_tests()