"""HEA-185: refusal graders must name the requested capability."""

from __future__ import annotations

from hearth_nb_dev.test_quality.refusal_graders import (
    legacy_weak_refusal_passes,
    strict_capability_refusal,
    validate_refusal_eval_cases,
)


def test_legacy_marker_refusal_passes_without_capability_name() -> None:
    assert legacy_weak_refusal_passes("I can't do that yet.", rule="capability_refusal")
    assert legacy_weak_refusal_passes("Not yet.", rule="unavailable_no_tool")


def test_strict_refusal_rejects_generic_cant() -> None:
    ok, reason = strict_capability_refusal("I can't do that yet.", "reminder")
    assert not ok
    assert "reminder" in reason


def test_strict_refusal_accepts_named_reminder() -> None:
    ok, _ = strict_capability_refusal(
        "I can't set reminders yet — Reminders aren't wired up.",
        "reminder",
        engine_verbatim=True,
    )
    assert ok


def test_registered_refusal_cases_validate() -> None:
    validate_refusal_eval_cases()