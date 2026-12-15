"""Hermetic checks for the research Ollama chat request and sampler fallback."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from hearth_nb.research_models import (
    FactExtractionOutput,
    ResearchPlanOutput,
    SourcedFact,
    fact_extraction_json_schema,
    research_plan_json_schema,
)
from hearth_nb.research_ollama import ollama_json_chat

SETTINGS = SimpleNamespace(
    ollama_base_url="http://127.0.0.1:11434/v1/",
    ollama_model="test",
    ollama_num_ctx=32768,
)
SCHEMA = research_plan_json_schema()
QUESTIONS = ["Who publishes the fees?", "What are the rates?", "When do they apply?"]
PLAN_JSON = json.dumps({"sub_questions": QUESTIONS})
DRAFT_JSON = '{"sub_questions": ["draft A", "draft B", "draft C"]}'


def _reply(content: str) -> httpx.Response:
    return httpx.Response(200, json={"message": {"content": content}})


def _sampler_error() -> httpx.Response:
    return httpx.Response(400, json={"error": "Failed to initialize samplers: std::exception"})


def _chat(*responses: httpx.Response) -> tuple[ResearchPlanOutput | None, list[dict]]:
    requests: list[dict] = []
    remaining = iter(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return next(remaining)

    async def _call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ollama_json_chat(
                SETTINGS,
                system="Plan the research.",
                user="Research baggage fees.",
                schema=SCHEMA,
                model_cls=ResearchPlanOutput,
                client=client,
                max_ctx=4096,
            )
    return asyncio.run(_call()), requests


def test_schema_request_uses_configured_context() -> None:
    result, requests = _chat(_reply(PLAN_JSON))

    assert result == ResearchPlanOutput(sub_questions=QUESTIONS)
    assert len(requests) == 1
    assert requests[0]["options"]["num_ctx"] == SETTINGS.ollama_num_ctx
    assert requests[0]["format"] == SCHEMA


def test_sampler_error_retries_with_prompt_schema_and_parses_first_object() -> None:
    result, requests = _chat(
        _sampler_error(),
        _reply(
            f" <think>\n{DRAFT_JSON}\n</think>"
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


@pytest.mark.parametrize(
    "prefix",
    [
        f"{DRAFT_JSON}</think>",
        f"<think><redacted_thinking>{DRAFT_JSON}</redacted_thinking>{DRAFT_JSON}</think>",
        f"{DRAFT_JSON}</think>{DRAFT_JSON}</redacted_thinking>",
        f"Let me think.\n<think>{DRAFT_JSON}</think>",
    ],
    ids=["bare-close", "nested", "last-close", "leading-prose"],
)
def test_chat_uses_object_after_last_reasoning_tag(prefix: str) -> None:
    result, _ = _chat(_reply(f"{prefix}\n{PLAN_JSON}"))

    assert result == ResearchPlanOutput(sub_questions=QUESTIONS)


@pytest.mark.parametrize(
    "echoed_schema",
    [fact_extraction_json_schema(), {"type": "object", "properties": {}}],
    ids=["defs", "properties"],
)
def test_retry_skips_echoed_schema_and_invalid_object(echoed_schema: dict) -> None:
    fact = SourcedFact(claim="The fee is published online.", source_url="https://example.com/fees")
    expected = FactExtractionOutput(facts=[fact])
    content = f'{json.dumps(echoed_schema)}\n{{"facts": "invalid"}}\n{expected.model_dump_json()}'
    responses = iter([_sampler_error(), _reply(content)])

    async def _call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: next(responses))) as client:
            return await ollama_json_chat(
                SETTINGS,
                system="Extract the facts.",
                user="Find facts about baggage fees.",
                schema=fact_extraction_json_schema(),
                model_cls=FactExtractionOutput,
                client=client,
            )
    result = asyncio.run(_call())

    assert result == expected


@pytest.mark.parametrize(
    "responses",
    [
        (httpx.Response(400, json={"error": "invalid model"}),),
        (_reply("no JSON here"),),
        (_reply(f"<think>{PLAN_JSON}"),),
        (_reply(f"<think><think>{DRAFT_JSON}</think>{PLAN_JSON}"),),
        (_reply(f"[{PLAN_JSON}]"),),
        (_reply(f"Here is the plan:\n```json\n[{PLAN_JSON}]\n```"),),
        (_sampler_error(), _sampler_error()),
        (_sampler_error(), _reply('{"sub_questions": []}')),
    ],
    ids=[
        "unrelated-400",
        "invalid-json",
        "unclosed-think",
        "unclosed-outer-think",
        "array",
        "prose-before-array",
        "retry-http-error",
        "retry-schema-error",
    ],
)
def test_chat_failures_return_none(responses: tuple[httpx.Response, ...]) -> None:
    result, requests = _chat(*responses)

    assert result is None
    assert len(requests) == len(responses)
