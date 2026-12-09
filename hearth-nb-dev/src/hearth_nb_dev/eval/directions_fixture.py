"""Hermetic directions provider and home address for shared eval cases (HEA-93)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from hearth_nb.directions.providers import FakeDirectionsProvider
from hearth_nb.directions.runtime import (
    reset_directions_backend_for_tests,
    set_directions_backend_for_tests,
)


_orig_home_getter = None


def apply_directions_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta or not meta.get("directions_eval_fixture"):
        return False
    global _orig_home_getter
    import hearth_nb.directions.runtime as rt

    if _orig_home_getter is None:
        _orig_home_getter = rt.get_saved_home_address
    if meta.get("directions_eval_no_home"):
        rt.get_saved_home_address = lambda: None  # type: ignore[method-assign]
    else:
        rt.get_saved_home_address = lambda: "123 Home St, San Francisco, CA"  # type: ignore[method-assign]
    fail = bool(meta.get("directions_eval_provider_fail"))
    set_directions_backend_for_tests(FakeDirectionsProvider(fail=fail))
    return True


def clear_directions_eval_fixture() -> None:
    global _orig_home_getter
    import hearth_nb.directions.runtime as rt

    if _orig_home_getter is not None:
        rt.get_saved_home_address = _orig_home_getter  # type: ignore[method-assign]
        _orig_home_getter = None
    reset_directions_backend_for_tests()