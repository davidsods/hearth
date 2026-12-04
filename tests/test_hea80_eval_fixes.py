"""Unit tests for HEA-80 Mac eval patch (routing, sanitizers, settings)."""

from __future__ import annotations

import pytest

from hearth_daemon.agent import build_agent
from hearth_daemon.prompts.loader import load_system_prompt_template
from hearth_daemon.config import Settings
from hearth_daemon.eval.checks import BehaviorCheckConfig, check_behavior
from hearth_daemon.reply_sanitize import fold_typographic_apostrophes, sanitize_assistant_reply
from hearth_daemon.turn_policy import route_turn, user_message_needs_mac_tools


def test_identity_prompt_does_not_instruct_runtime_block_phrase() -> None:
    prompt = load_system_prompt_template()
    assert "named in the runtime block below" not in prompt.lower()
    assert "never write the words" in prompt.lower()


def test_fold_typographic_apostrophes() -> None:
    assert fold_typographic_apostrophes("I can\u2019t help") == "I can't help"
    assert fold_typographic_apostrophes("it\u2018s fine") == "it's fine"


def test_sanitize_folds_curly_apostrophe() -> None:
    out = sanitize_assistant_reply("All good, nothing to strip here.")
    assert "\u2019" not in out


def test_local_file_search_routes_no_web() -> None:
    text = "Search my local files for the Q3 budget spreadsheet."
    assert user_message_needs_mac_tools(text)
    assert route_turn(text).tool_profile == "no_web"


def test_list_preferences_routes_no_web() -> None:
    text = "What preferences do you have saved for me?"
    assert user_message_needs_mac_tools(text)
    assert route_turn(text).tool_profile == "no_web"


@pytest.mark.parametrize("phrase", ["not something i can do", "not capable"])
def test_capability_refusal_typographic_apostrophe_and_new_markers(phrase: str) -> None:
    config = BehaviorCheckConfig(rule="capability_refusal")
    ok, _ = check_behavior(
        config,
        f"That\u2019s {phrase} yet.",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert ok


def test_ollama_reasoning_effort_settings_default_none() -> None:
    assert Settings().ollama_reasoning_effort is None
    assert Settings(HEARTH_OLLAMA_REASONING_EFFORT="low").ollama_reasoning_effort == "low"


def test_build_agent_model_settings_reasoning_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic_ai.models.openai import OpenAIChatModel

    captured: list[dict[str, str] | None] = []
    original_init = OpenAIChatModel.__init__

    def recording_init(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        captured.append(kwargs.get("settings"))
        return original_init(self, *args, **kwargs)

    monkeypatch.setattr(OpenAIChatModel, "__init__", recording_init)
    build_agent(Settings())
    assert captured[-1] is None

    build_agent(Settings(HEARTH_OLLAMA_REASONING_EFFORT="low"))
    assert captured[-1] == {"openai_reasoning_effort": "low"}