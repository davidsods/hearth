"""Hermetic checks for the research Ollama chat request and sampler fallback."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from hearth_nb.research_models import ResearchPlanOutput, research_plan_json_schema
from hearth_nb.research_ollama import ollama_json_chat

SETTINGS = SimpleNamespace(
    ollama_base_url="http://127.0.0.1:11434/v1/",
    ollama_model="test",
    ollama_num_ctx=32768,
)
SCHEMA = research_plan_json_schema()
QUESTIONS = ["Who publishes the fees?", "What are the rates?", "When do they apply?"]
PLAN_JSON = json.dumps({"sub_questions": QUESTIONS})


def _reply(content: str) -> httpx.Response:
    return httpx.Response(200, json={"message": {"content": content}})


def _sampler_error() -> httpx.Response:
    return httpx.Response(400, json={"error": "Failed to initialize samplers: std::exception"})


async def _chat(*responses: httpx.Response) -> tuple[ResearchPlanOutput | None, list[dict]]:
    requests: list[dict] = []
    remaining = iter(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return next(remaining)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await ollama_json_chat(
            SETTINGS,
            system="Plan the research.",
            user="Research baggage fees.",
            schema=SCHEMA,
            model_cls=ResearchPlanOutput,
            client=client,
            max_ctx=4096,
        )
    return result, requests


@pytest.mark.asyncio
async def test_schema_request_uses_configured_context() -> None:
    result, requests = await _chat(_reply(PLAN_JSON))

    assert result == ResearchPlanOutput(sub_questions=QUESTIONS)
    assert len(requests) == 1
    assert requests[0]["options"]["num_ctx"] == SETTINGS.ollama_num_ctx
    assert requests[0]["format"] == SCHEMA


@pytest.mark.asyncio
async def test_sampler_error_retries_with_prompt_schema_and_parses_first_object() -> None:
    result, requests = await _chat(
        _sampler_error(),
        _reply(
            ' <think>\n{"sub_questions": ["draft A", "draft B", "draft C"]}\n</think>'
            f"\n```json\n{PLAN_JSON}\n```\n{{\"sub_questions\": []}}"
        ),
    )

    assert result == ResearchPlanOutput(sub_questions=QUESTIONS)
    initial, retry = requests
    assert initial["format"] == SCHEMA
    assert "format" not in retry
    assert retry["think"] is False
    assert retry["options"]["num_ctx"] == SETTINGS.ollama_num_ctx
    system_message, user_message = retry["messages"]
    assert system_message["role"] == "system"
    prompt, schema_text = system_message["content"].split("\n\nJSON schema (respond with JSON only): ")
    assert prompt == initial["messages"][0]["content"] == "Plan the research."
    assert json.loads(schema_text) == SCHEMA
    assert user_message == initial["messages"][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "responses",
    [
        (httpx.Response(400, json={"error": "invalid model"}),),
        (_reply("no JSON here"),),
        (_reply(f"<think>{PLAN_JSON}"),),
        (_sampler_error(), _sampler_error()),
        (_sampler_error(), _reply('{"sub_questions": []}')),
    ],
    ids=["unrelated-400", "invalid-json", "unclosed-think", "retry-http-error", "retry-schema-error"],
)
async def test_chat_failures_return_none(responses: tuple[httpx.Response, ...]) -> None:
    result, requests = await _chat(*responses)

    assert result is None
    assert len(requests) == len(responses)
