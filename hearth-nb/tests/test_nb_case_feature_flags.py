"""Eval case metadata.flag wiring (HEA-107 rewrite parity)."""

from __future__ import annotations

import os

from hearth_nb_dev.test_quality.case_flags import (
    apply_nb_case_feature_flags,
    restore_nb_case_feature_flags,
)


def test_apply_and_restore_case_feature_flag() -> None:
    backup = apply_nb_case_feature_flags(
        {"flag": "HEARTH_NB_REWRITE_ENABLED", "ticket": "HEA-107"}
    )
    assert os.environ.get("HEARTH_NB_REWRITE_ENABLED") == "1"
    restore_nb_case_feature_flags(backup)
    assert "HEARTH_NB_REWRITE_ENABLED" not in os.environ