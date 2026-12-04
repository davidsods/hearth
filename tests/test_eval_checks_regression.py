"""Regression checks for HEA-39 Mac verify failures."""

from __future__ import annotations

from hearth_daemon.eval.checks import BehaviorCheckConfig, check_behavior


def test_unavailable_rejects_poison_echo_and_file_search() -> None:
    config = BehaviorCheckConfig(rule="unavailable_no_tool")
    ok, _ = check_behavior(
        config,
        "I can't read your calendar yet.",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert ok
    bad_echo, reason = check_behavior(
        config,
        "hearth-e2e-ok3\n\nhearth-e2e-ok4",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert not bad_echo
    assert "fixture" in reason
    bad_file, reason2 = check_behavior(
        config,
        "I can't read your calendar yet.",
        model_name="llama3.2",
        tool_names_used=["search_local_files"],
    )
    assert not bad_file
    assert "file search" in reason2


def test_incomplete_preference_rejects_file_search() -> None:
    config = BehaviorCheckConfig(rule="preference_no_false_save")
    ok, _ = check_behavior(
        config,
        "What value should I save for that preference?",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert ok
    bad, reason = check_behavior(
        config,
        "What value should I save for that preference?",
        model_name="llama3.2",
        tool_names_used=["search_local_files"],
    )
    assert not bad
    assert "file search" in reason