"""HEA-404: Ollama model stops are resolved per native base URL and variant."""

from __future__ import annotations

import asyncio
import io
import json
import urllib.request
from email.message import Message
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from urllib.error import URLError
from urllib.response import addinfourl

import httpx
import pytest

from hearth_nb import intent_router_ollama as router
from hearth_nb.intent_router import TurnIntent
from hearth_nb.ollama_defaults import GPT_OSS_20B_MODEL, NANBEIGE_BASE_MODEL

_BASE = "http://127.0.0.1:11434"
_OTHER_BASE = "http://127.0.0.1:11435"
_OTHER_MODEL = "nanbeige/Nanbeige4.3-3B:q4_k_m"
_DEFAULT_STOPS = ["}", "<|im_end|>", "<|im_start|>"]


def _show_response(body: bytes, *, status: int = 200) -> MagicMock:
    response = MagicMock(status=status)
    response.__enter__.return_value = response
    response.read.return_value = body
    return response


@pytest.fixture
def show_opener(monkeypatch: pytest.MonkeyPatch) -> Mock:
    opener = Mock()
    monkeypatch.setattr(router, "build_opener", Mock(return_value=opener))
    return opener


def _classify(model: str, base: str = _BASE, *, content: str | None = None) -> dict:
    requests = []
    if content is None:
        content = '{"intent":"question_no_tools","confidence":0.9}'

    def chat(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{base}/api/chat"
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"done_reason": "stop", "message": {"content": content}})

    async def run() -> TurnIntent | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(chat)) as client:
            settings = SimpleNamespace(
                ollama_model=model, ollama_base_url=f"{base}/v1", ollama_num_ctx=4096
            )
            return await router.classify_turn_intent_ollama(
                "Who wrote Hamlet?", settings, client=client
            )

    assert asyncio.run(run()) is TurnIntent.QUESTION_NO_TOOLS
    (request,) = requests
    return request["options"]


def test_show_parameters_parse_in_order_and_disable_proxies(show_opener: Mock) -> None:
    parameters = "\n".join(
        (
            "temperature 0.7",
            'stop                           "<first>"',
            "stop\t<second>",
            r'stop "x\t\"y\\z"',
            r'stop "\x1b"',
            "stop <first>",
            'stop "}"',
            'stop ""',
            'stop "unclosed',
            "stop",
        )
    )
    payload = {"parameters": parameters, "modelfile": "PARAMETER stop <ignored>"}
    show_opener.open.return_value = _show_response(json.dumps(payload).encode())

    assert _classify(_OTHER_MODEL)["stop"] == ["}", "<first>", "<second>", 'x\t"y\\z', "\x1b"]

    (request,) = show_opener.open.call_args.args
    assert isinstance(request, urllib.request.Request)
    assert request.full_url == f"{_BASE}/api/show"
    assert request.get_method() == "POST"
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data) == {"model": _OTHER_MODEL}
    assert show_opener.open.call_args.kwargs == {"timeout": 2.0}
    proxy, _redirect = router.build_opener.call_args.args
    assert isinstance(proxy, urllib.request.ProxyHandler)
    assert proxy.proxies == {}


@pytest.mark.parametrize("parameters", [None, 'stop "}"\nstop ""', {"stop": "<wrong type>"}])
def test_modelfile_fallback(show_opener: Mock, parameters: object) -> None:
    payload = {
        "parameters": parameters,
        "modelfile": "\n".join(
            (
                "FROM test",
                "PARAMETER temperature 0.7",
                'PARAMETER   stop "<file-first>"',
                "PARAMETER\tstop\t<file-second>",
                "PARAMETER stop <file-first>",
                "PARAMETER stop }",
                'PARAMETER stop ""',
            )
        ),
    }
    show_opener.open.return_value = _show_response(json.dumps(payload).encode())
    assert _classify(_OTHER_MODEL)["stop"] == ["}", "<file-first>", "<file-second>"]


def test_distinct_variants_and_bases_get_separate_cached_stop_lists(show_opener: Mock) -> None:
    show_opener.open.side_effect = [
        _show_response(br'{"parameters":"stop \"<|im_end|>\"\nstop \"<|im_start|>\""}'),
        _show_response(b'{"parameters":"stop <other-variant>"}'),
        _show_response(b'{"parameters":"stop <other-base>"}'),
    ]

    stopped_object = '{"intent":"question_no_tools","confidence":0.9'
    assert _classify(NANBEIGE_BASE_MODEL, content=stopped_object) == {
        "num_ctx": 4096,
        "num_predict": 128,
        "stop": _DEFAULT_STOPS,
    }
    assert _classify(NANBEIGE_BASE_MODEL)["stop"] == _DEFAULT_STOPS
    assert _classify(_OTHER_MODEL)["stop"] == ["}", "<other-variant>"]
    assert _classify(_OTHER_MODEL, _OTHER_BASE)["stop"] == ["}", "<other-base>"]
    assert _classify(_OTHER_MODEL, _OTHER_BASE)["stop"] == ["}", "<other-base>"]
    assert _classify(_OTHER_MODEL)["stop"] == ["}", "<other-variant>"]
    assert [
        (call.args[0].full_url, json.loads(call.args[0].data)["model"])
        for call in show_opener.open.call_args_list
    ] == [
        (f"{_BASE}/api/show", NANBEIGE_BASE_MODEL),
        (f"{_BASE}/api/show", _OTHER_MODEL),
        (f"{_OTHER_BASE}/api/show", _OTHER_MODEL),
    ]


def test_cache_is_bounded_and_keeps_recently_used_keys(show_opener: Mock) -> None:
    show_opener.open.return_value = _show_response(b'{"parameters":"stop <model-stop>"}')
    for index in range(32):
        assert router._lookup_model_stops(_BASE, f"nanbeige:test-{index}") == ("<model-stop>",)

    router._lookup_model_stops(_BASE, "nanbeige:test-0")
    router._lookup_model_stops(_BASE, "nanbeige:test-32")
    router._lookup_model_stops(_BASE, "nanbeige:test-0")
    assert show_opener.open.call_count == 33
    router._lookup_model_stops(_BASE, "nanbeige:test-1")
    assert show_opener.open.call_count == 34
    assert router._lookup_model_stops.cache_info().currsize == 32


@pytest.mark.parametrize("error", [TimeoutError("timed out"), URLError("connection refused")])
def test_lookup_errors_use_cached_nanbeige_fallback(show_opener: Mock, error: Exception) -> None:
    show_opener.open.side_effect = error
    assert _classify(NANBEIGE_BASE_MODEL)["stop"] == _DEFAULT_STOPS
    assert _classify(NANBEIGE_BASE_MODEL)["stop"] == _DEFAULT_STOPS
    assert show_opener.open.call_count == 1


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (404, b'{"parameters":"stop <unexpected>"}'),
        (200, b'{"parameters":'),
        (200, b"[]"),
        (200, b"{}"),
        (200, b'{"parameters":null,"modelfile":17}'),
        (200, b'{"parameters":"stop }"}'),
    ],
)
def test_bad_or_empty_response_uses_nanbeige_fallback(
    show_opener: Mock, status: int, body: bytes
) -> None:
    show_opener.open.return_value = _show_response(body, status=status)
    assert _classify(NANBEIGE_BASE_MODEL)["stop"] == _DEFAULT_STOPS
    assert show_opener.open.call_count == 1


def test_non_loopback_and_non_nanbeige_skip_show(show_opener: Mock) -> None:
    assert _classify(NANBEIGE_BASE_MODEL, "http://ollama.example:11434")["stop"] == _DEFAULT_STOPS
    assert "stop" not in _classify(GPT_OSS_20B_MODEL)
    show_opener.open.assert_not_called()


def test_show_redirect_cannot_leave_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def redirect(_handler: urllib.request.HTTPHandler, request: urllib.request.Request) -> addinfourl:
        seen.append(request.full_url)
        headers = Message()
        headers["Location"] = "http://ollama.example/api/show"
        response = addinfourl(io.BytesIO(), headers, request.full_url, 302)
        response.msg = "Found"
        return response

    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", redirect)
    monkeypatch.setattr(router, "build_opener", urllib.request.build_opener)
    assert _classify(NANBEIGE_BASE_MODEL)["stop"] == _DEFAULT_STOPS
    assert seen == [f"{_BASE}/api/show"]
