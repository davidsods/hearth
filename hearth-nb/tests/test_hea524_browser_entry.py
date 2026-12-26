"""Replay qwen4's text-only response against the saved-fill and sign-in fixtures."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from nanobot.agent.runner import AgentRunSpec
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import CONTEXT_SAFETY_BUFFER, LLMResponse
from nanobot.utils.llm_runtime import LLMRuntime

from hearth_nb.app import HearthOllamaProvider
from hearth_nb.browser.tools import BrowserOpenTool
from hearth_nb.document_memory import hearth_db_store
from hearth_nb.settings import get_settings
from hearth_nb.turn.handlers.agent_loop import HearthAgentRunner
from test_hea416_browser_e2e import _CASES, _FORM, _REPLIES, _SIGN_IN, _assert_fixture, _route_replay, _tool_steps
from test_hea416_general_browser import flags, run_turn  # noqa: F401

_BASE = "http://127.0.0.1:8765"
_FLAG = "HEARTH_NB_BROWSER_QWEN_ENTRY_ENABLED"
_MODEL = "qwen4:35b-a3b"
_NO_CALL = "I tried to open the page, but it appears unreachable."


@pytest.mark.parametrize("name", [_SIGN_IN, _FORM])
def test_qwen_retries_browser_entry_before_replying(monkeypatch, name):
    monkeypatch.setenv(_FLAG, "1")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", _MODEL)
    case = _CASES[name]
    meta = case["metadata"]
    memory = hearth_db_store(get_settings().data_dir)
    for key, value in meta.get("nb_eval_preferences", {}).items():
        memory.set_preference(key, value)
    lookup = Mock(wraps=memory.get_preference)
    monkeypatch.setattr(memory, "get_preference", lookup)
    backend = _route_replay(_BASE, meta)
    prompt = case["inputs"]["prompt"].replace("LOCAL_BROWSER_EVAL_BASE", _BASE)
    steps = [_NO_CALL, *_tool_steps(name, _BASE)]
    if name == _FORM:
        steps.append(_REPLIES[name])

    reply, _, messages, deliveries = run_turn(monkeypatch, backend, steps, prompt=prompt)

    _assert_fixture(meta, backend)
    assert deliveries == [reply]
    assert _NO_CALL not in repr(messages) + reply
    assert "Call browser_open now" in messages[0][-1]["content"]
    assert "No browser action has run yet" in messages[1][-1]["content"]
    if name == _SIGN_IN:
        lookup.assert_not_called()
        assert len(messages) == 2
        assert "Enter your password on the website" in reply
        assert "fixture-form-sentinel" not in repr(messages) + reply
    else:
        assert "value saved:KEY" in messages[0][-1]["content"]
        assert [call.args[0] for call in lookup.call_args_list] == list(meta["nb_eval_preferences"])
        for value in meta["nb_eval_preferences"].values():
            assert value not in repr(messages) + reply


@pytest.mark.parametrize(("flag", "model", "expected_requests"), [
    (None, _MODEL, 1),
    ("1", "gpt-oss:20b", 1),
    ("1", _MODEL, 2),
])
def test_qwen_entry_is_default_off_and_retries_at_most_once(monkeypatch, flag, model, expected_requests):
    monkeypatch.delenv(_FLAG, raising=False)
    if flag:
        monkeypatch.setenv(_FLAG, flag)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", model)
    case = _CASES[_SIGN_IN]
    backend = _route_replay(_BASE, case["metadata"])
    prompt = case["inputs"]["prompt"].replace("LOCAL_BROWSER_EVAL_BASE", _BASE)

    reply, _, messages, _ = run_turn(monkeypatch, backend, [_NO_CALL] * expected_requests, prompt=prompt)

    assert len(messages) == expected_requests
    assert not backend.fetched and not backend.edits and not backend.dispatched
    if expected_requests == 2:
        assert reply == "I couldn't open the page in Hearth's browser."
    else:
        assert "Call browser_open now" not in repr(messages)


def test_qwen_entry_skips_retry_when_amended_prompt_exceeds_context_budget(monkeypatch):
    hint = "Call browser_open now with the exact URL in the user's request."
    messages = [
        {"role": "system", "content": "Follow Hearth's browser rules. " * 128},
        {"role": "user", "content": f"Use your browser to open {_BASE}/members.\n\n{hint}"},
    ]
    tools = ToolRegistry()
    tools.register(BrowserOpenTool())
    provider = HearthOllamaProvider(
        api_key="test", api_base="http://127.0.0.1:11434/v1", model=_MODEL,
        keep_alive="0", num_ctx=4096,
    )
    initial_tokens, _ = provider.estimate_prompt_tokens(messages, tools.get_definitions())
    # Leave one input token of headroom for the initial prompt.
    input_budget = initial_tokens + 1
    context_window = input_budget + CONTEXT_SAFETY_BUFFER + provider.generation.max_tokens
    respond = AsyncMock(return_value=LLMResponse(_NO_CALL))
    monkeypatch.setattr(provider, "chat_stream_with_retry", respond)
    runtime = LLMRuntime.capture(provider, _MODEL, context_window_tokens=context_window)
    spec = AgentRunSpec(
        initial_messages=messages, tools=tools, runtime=runtime,
        max_iterations=2, max_tool_result_chars=2400,
        consolidate_history=AsyncMock(return_value=None),
    )

    async def run():
        try:
            return await HearthAgentRunner(hint).run(spec)
        finally:
            await provider.aclose()

    result = asyncio.run(run())

    respond.assert_awaited_once()
    assert result.final_content == "I couldn't open the page in Hearth's browser."
    assert result.error is None


@pytest.mark.parametrize("request_suffix", [
    ". Follow the links and compare the prices.",
    ". Then fill #password with saved detail web_password.",
])
def test_qwen_entry_stays_out_of_other_browser_workflows(monkeypatch, request_suffix):
    monkeypatch.setenv(_FLAG, "1")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", _MODEL)
    backend = _route_replay(_BASE, _CASES[_SIGN_IN]["metadata"])
    prompt = f"Use your browser to open {_BASE}/members{request_suffix}"

    _, _, messages, _ = run_turn(monkeypatch, backend, [_NO_CALL], prompt=prompt)

    assert len(messages) == 1
    assert "Call browser_open now" not in repr(messages)
    assert not backend.fetched and not backend.edits and not backend.dispatched
