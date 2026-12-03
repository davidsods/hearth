"""Hermetic eval skips requires_live_web cases."""

from __future__ import annotations

import os

from hearth_daemon.eval.runner import expected_skip_from_metadata


def test_requires_live_web_skipped_when_hermetic(monkeypatch) -> None:
    monkeypatch.setenv("HEARTH_EVAL_HERMETIC_ONLY", "1")
    skip, reason = expected_skip_from_metadata({"requires_live_web": True})
    assert skip
    assert "hermetic" in reason.lower()


def test_requires_live_web_runs_without_flag(monkeypatch) -> None:
    monkeypatch.delenv("HEARTH_EVAL_HERMETIC_ONLY", raising=False)
    skip, _ = expected_skip_from_metadata({"requires_live_web": True})
    assert not skip