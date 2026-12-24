"""Regression coverage for recorded tool argument replay."""

import json

import pytest

from hearth_nb.eval_recorded_reply import next_eval_llm_response
from hearth_nb_dev.eval.nb_mock_replay import arm_in_process_recorded_reply, reset_in_process_recorded_reply

FIRST = {"url": "https://browser.example/first"}
SECOND = {"url": "https://browser.example/second"}


def test_mock_replay_reports_short_tool_argument_sequence():
    with pytest.raises(ValueError, match=r"browser_open.*expected 2.*supplied 1"):
        arm_in_process_recorded_reply({
            "nb_recorded_reply": True,
            "mock_reply": "Done.",
            "mock_call_tools": ["browser_open", "browser_read", "browser_open"],
            "nb_mock_tool_arguments": {"browser_open": [FIRST]},
        })


@pytest.mark.parametrize(("tools", "consumed"), [
    (["browser_open", "browser_read", "browser_open"], 2),
    (["browser_read"], 0),
])
def test_mock_replay_reports_surplus_tool_argument_sequence(tools, consumed):
    with pytest.raises(ValueError, match=rf"browser_open.*supplied 3.*consumed {consumed}"):
        arm_in_process_recorded_reply({
            "nb_recorded_reply": True,
            "mock_reply": "Done.",
            "mock_call_tools": tools,
            "nb_mock_tool_arguments": {"browser_open": [FIRST, SECOND, FIRST]},
        })


@pytest.mark.parametrize(("arguments", "expected"), [
    (FIRST, [FIRST, FIRST]),
    ([FIRST, SECOND], [FIRST, SECOND]),
], ids=["mapping", "sequence"])
def test_mock_replay_supplies_arguments_for_repeated_tool_calls(monkeypatch, arguments, expected):
    monkeypatch.setenv("HEARTH_EGRESS_EVAL_MODE", "1")
    token = arm_in_process_recorded_reply({
        "nb_recorded_reply": True,
        "mock_reply": "Done.",
        "mock_call_tools": ["browser_open", "browser_open"],
        "nb_mock_tool_arguments": {"browser_open": arguments},
    })
    try:
        for args in expected:
            response = next_eval_llm_response()
            assert response is not None
            assert json.loads(response.tool_calls[0].arguments) == args
    finally:
        reset_in_process_recorded_reply(token)
