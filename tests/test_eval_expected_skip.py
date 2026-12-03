"""Expected-skip metadata for unmerged features."""

from __future__ import annotations

from hearth_daemon.eval.runner import expected_skip_from_metadata


def test_skip_when_flag_set() -> None:
    skip, reason = expected_skip_from_metadata(
        {
            "expected_skip": True,
            "expected_skip_reason": "Needs PR #47",
        }
    )
    assert skip
    assert "PR #47" in reason


def test_no_skip_by_default() -> None:
    assert expected_skip_from_metadata({}) == (False, "")