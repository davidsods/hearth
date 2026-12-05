"""Recorded Ollama OpenAI-compatible tool-call responses parse without loss or duplication."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from hearth_nb.app import HearthOllamaProvider, build_config, load_settings, _provider
from nanobot.agent.runner import AgentRunSpec, AgentRunner
from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.utils.llm_runtime import LLMRuntime

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ollama_tool_responses"


def _provider_for_parse() -> HearthOllamaProvider:
    return HearthOllamaProvider(
        api_key="ollama",
        api_base="http://127.0.0.1:11434/v1",
        model="llama3.2",
        keep_alive="30m",
        num_ctx=8192,
    )


@pytest.mark.parametrize(
    "fixture_name",
    ["llama32_search_web_completion.json", "gpt_oss_search_web_completion.json"],
)
def test_recorded_completion_yields_single_search_web_call(fixture_name: str) -> None:
    payload = json.loads((_FIXTURES / fixture_name).read_text())
    response = _provider_for_parse()._parse(payload)
    assert response.finish_reason == "tool_calls"
    assert len(response.tool_calls) == 1
    call = response.tool_calls[0]
    assert call.name == "search_web"
    assert call.arguments == {"query": "Paris weather"}
    assert call.id


def _stream_chunks_from_tool_response(model: str) -> list[dict[str, Any]]:
    """Build SSE chunks like Ollama's OpenAI-compatible streaming for one tool call."""
    return [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": f"call_stream_{model}",
                                "type": "function",
                                "function": {"name": "search_web", "arguments": ""},
                            }
                        ],
                    },
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": '{"query": "Paris weather"}'},
                            }
                        ],
                    },
                }
            ]
        },
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]


@pytest.mark.parametrize("model", ["llama3.2", "gpt-oss:20b"])
def test_streaming_chunks_yield_single_tool_call(model: str) -> None:
    parsed = HearthOllamaProvider._parse_chunks(_stream_chunks_from_tool_response(model))
    assert len(parsed.tool_calls) == 1
    assert parsed.tool_calls[0].name == "search_web"
    assert parsed.tool_calls[0].arguments == {"query": "Paris weather"}


class _SearchWebTool(Tool):
    @property
    def name(self) -> str:
        return "search_web"

    @property
    def description(self) -> str:
        return "Search the web"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        }

    async def execute(self, query: str) -> ToolResult:
        return ToolResult(json.dumps({"ok": True, "query": query}))


class _ToolCallOllama(BaseHTTPRequestHandler):
    scripts: list[list[bytes]] = []

    def do_POST(self) -> None:  # noqa: N802
        script = _ToolCallOllama.scripts.pop(0)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(script)))
        self.end_headers()
        self.wfile.write(script)

    def log_message(self, format: str, *args: object) -> None:
        return


def _sse_from_chunks(chunks: list[dict[str, Any]]) -> bytes:
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


@pytest.mark.parametrize("model", ["llama3.2", "gpt-oss:20b"])
def test_runner_executes_exactly_one_tool_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    tool_chunk_script = _sse_from_chunks(_stream_chunks_from_tool_response(model))
    final_script = _sse_from_chunks(
        [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": "done"},
                        "finish_reason": None,
                    }
                ]
            },
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
    )
    _ToolCallOllama.scripts = [tool_chunk_script, final_script]
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ToolCallOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", model)
    monkeypatch.setenv("HEARTH_INSTALL_RAM_GB", "48")

    settings = load_settings()
    config = build_config(settings)
    registry = ToolRegistry()
    registry.register(_SearchWebTool())
    from hearth_nb.app import _provider

    provider = _provider(config, settings)
    runtime = LLMRuntime.capture(
        provider,
        config.agents.defaults.model,
        context_window_tokens=config.agents.defaults.context_window_tokens,
    )
    async def _keep_history(messages: list[dict[str, Any]], summary: str | None) -> str | None:
        del messages, summary
        return None

    spec = AgentRunSpec(
        initial_messages=[{"role": "user", "content": "Look up Paris weather on the web"}],
        tools=registry,
        runtime=runtime,
        max_iterations=4,
        max_tool_result_chars=4000,
        consolidate_history=_keep_history,
        workspace=config.workspace_path,
        session_key="hearth-nb-tool-parse",
    )
    async def _run() -> Any:
        try:
            return await AgentRunner().run(spec)
        finally:
            await provider.aclose()

    try:
        result = asyncio.run(_run())
    finally:
        server.shutdown()

    assert result.final_content == "done"
    assert len(_ToolCallOllama.scripts) == 0