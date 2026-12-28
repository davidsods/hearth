"""HEA-404: Ollama model stops are resolved per native base URL and variant."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from hearth_nb import intent_router_ollama as router
from hearth_nb.intent_router import TurnIntent
from hearth_nb.ollama_defaults import GPT_OSS_20B_MODEL, NANBEIGE_BASE_MODEL

_BASE = "http://127.0.0.1:11434"
_OTHER_BASE = "http://127.0.0.1:11435"
_OTHER_MODEL = "nanbeige/Nanbeige4.3-3B:q4_k_m"
_DEFAULT_STOPS = ["}", "<|im_end|>", "<|im_start|>"]


class FakeShow:
    """Stands in for the /api/show request; records (base, model) lookups."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.responses: dict[tuple[str, str], tuple[str, ...] | None] = {}
        self.default: tuple[str, ...] | None = None

    async def __call__(self, native_base: str, model: str) -> tuple[str, ...] | None:
        self.calls.append((native_base, model))
        return self.responses.get((native_base, model), self.default)


@pytest.fixture
def show(monkeypatch: pytest.MonkeyPatch) -> FakeShow:
    fake = FakeShow()
    monkeypatch.setattr(router, "_fetch_model_stops", fake)
    return fake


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


# --- /api/show response parsing -------------------------------------------------


@pytest.mark.parametrize(
    ("parameters", "expected"),
    [
        (
            "\n".join(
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
            ),
            ("<first>", "<second>", 'x\t"y\\z', "\x1b"),
        ),
        ('stop "<|im_end|>"\nstop "<|im_start|>"', ("<|im_end|>", "<|im_start|>")),
        ('stop "}"\nstop ""', ("<ignored>",)),
        (None, ("<ignored>",)),
        ({"stop": "<wrong type>"}, ("<ignored>",)),
    ],
)
def test_show_parameters_parse_in_order(parameters: object, expected: tuple[str, ...]) -> None:
    raw = json.dumps({"parameters": parameters, "modelfile": "PARAMETER stop <ignored>"}).encode()
    assert router._model_stops_from_show_payload(raw) == expected


def test_modelfile_fallback_when_parameters_have_no_stops() -> None:
    modelfile = "\n".join(
        (
            "FROM test",
            "PARAMETER temperature 0.7",
            'PARAMETER   stop "<file-first>"',
            "PARAMETER\tstop\t<file-second>",
            "PARAMETER stop <file-first>",
            "PARAMETER stop }",
            'PARAMETER stop ""',
        )
    )
    raw = json.dumps({"parameters": None, "modelfile": modelfile}).encode()
    assert router._model_stops_from_show_payload(raw) == ("<file-first>", "<file-second>")


@pytest.mark.parametrize("raw", [b'{"parameters":', b"[]", b"\xff\xfe"])
def test_malformed_show_body_is_a_failure(raw: bytes) -> None:
    assert router._model_stops_from_show_payload(raw) is None


def test_show_body_without_stops_is_empty_not_failure() -> None:
    assert router._model_stops_from_show_payload(b"{}") == ()


# --- real HTTP path against a local fake Ollama ---------------------------------


class FakeOllama:
    """Minimal loopback HTTP server answering POST /api/show."""

    def __init__(self, body: bytes, *, status: int = 200, delay: float = 0.0, drip: bool = False):
        self.body = body
        self.status = status
        self.delay = delay
        self.drip = drip
        self.requests: list[bytes] = []
        self.disconnected = asyncio.Event()
        self._server: asyncio.Server | None = None

    @property
    def base(self) -> str:
        assert self._server is not None
        port = self._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}"

    async def __aenter__(self) -> FakeOllama:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.decode().split("\r\n"):
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1])
            self.requests.append(await reader.readexactly(length))
            if self.drip:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{")
                for _ in range(100):
                    await writer.drain()
                    await asyncio.sleep(0.3)
                    writer.write(b" ")
                return
            if self.delay:
                await asyncio.sleep(self.delay)
            reason = "OK" if self.status == 200 else "Found" if self.status == 302 else "Not Found"
            extra = "Location: http://ollama.example/api/show\r\n" if self.status == 302 else ""
            writer.write(
                f"HTTP/1.1 {self.status} {reason}\r\n{extra}Content-Length: {len(self.body)}\r\n"
                "Connection: close\r\n\r\n".encode()
                + self.body
            )
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass
            self.disconnected.set()


_REAL_FETCH = router._fetch_model_stops


@pytest.fixture
def real_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(router, "_fetch_model_stops", _REAL_FETCH)


def test_live_show_request_parses_parameters(real_fetch: None) -> None:
    async def run() -> tuple[dict, list[bytes]]:
        body = json.dumps({"parameters": 'stop "<|im_end|>"\nstop "<|im_start|>"'}).encode()
        async with FakeOllama(body) as ollama:
            options = await asyncio.to_thread(_classify, NANBEIGE_BASE_MODEL, ollama.base)
            return options, ollama.requests

    options, requests = asyncio.run(run())
    assert options["stop"] == _DEFAULT_STOPS
    assert [json.loads(r) for r in requests] == [{"model": NANBEIGE_BASE_MODEL}]


@pytest.mark.parametrize("status", [302, 404, 500])
def test_live_show_non_200_or_redirect_falls_back(real_fetch: None, status: int) -> None:
    async def run() -> dict:
        body = json.dumps({"parameters": 'stop "<unexpected>"'}).encode()
        async with FakeOllama(body, status=status) as ollama:
            return await asyncio.to_thread(_classify, _OTHER_MODEL, ollama.base)

    assert asyncio.run(run())["stop"] == _DEFAULT_STOPS


def test_live_show_connection_refused_falls_back(real_fetch: None) -> None:
    async def closed_port() -> str:
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        server.close()
        await server.wait_closed()
        return f"http://127.0.0.1:{port}"

    base = asyncio.run(closed_port())
    assert _classify(NANBEIGE_BASE_MODEL, base)["stop"] == _DEFAULT_STOPS


def test_slow_drip_show_is_bounded_and_closed_by_deadline(
    real_fetch: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(router, "_MODEL_SHOW_TIMEOUT_SEC", 0.6)

    async def run() -> tuple[float, dict, bool]:
        async with FakeOllama(b"", drip=True) as ollama:
            started = time.monotonic()
            options = await asyncio.to_thread(_classify, _OTHER_MODEL, ollama.base)
            elapsed = time.monotonic() - started
            # The server sees the client hang up soon after the deadline, not 30 s later.
            try:
                await asyncio.wait_for(ollama.disconnected.wait(), timeout=2.0)
                closed = True
            except TimeoutError:
                closed = False
            return elapsed, options, closed

    elapsed, options, closed = asyncio.run(run())
    assert options["stop"] == _DEFAULT_STOPS
    assert elapsed < 2.5
    assert closed


# --- caching, fallback, variants ------------------------------------------------


def test_distinct_variants_and_bases_get_separate_cached_stop_lists(show: FakeShow) -> None:
    show.responses = {
        (_BASE, NANBEIGE_BASE_MODEL): ("<|im_end|>", "<|im_start|>"),
        (_BASE, _OTHER_MODEL): ("<other-variant>",),
        (_OTHER_BASE, _OTHER_MODEL): ("<other-base>",),
    }
    stopped_object = '{"intent":"question_no_tools","confidence":0.9'
    assert _classify(NANBEIGE_BASE_MODEL, content=stopped_object) == {
        "num_ctx": 4096,
        "temperature": 0,
        "num_predict": 128,
        "stop": _DEFAULT_STOPS,
    }
    assert _classify(NANBEIGE_BASE_MODEL)["stop"] == _DEFAULT_STOPS
    assert _classify(_OTHER_MODEL)["stop"] == ["}", "<other-variant>"]
    assert _classify(_OTHER_MODEL, _OTHER_BASE)["stop"] == ["}", "<other-base>"]
    assert _classify(_OTHER_MODEL, _OTHER_BASE)["stop"] == ["}", "<other-base>"]
    assert _classify(_OTHER_MODEL)["stop"] == ["}", "<other-variant>"]
    assert show.calls == [
        (_BASE, NANBEIGE_BASE_MODEL),
        (_BASE, _OTHER_MODEL),
        (_OTHER_BASE, _OTHER_MODEL),
    ]


def test_successful_empty_lookup_is_cached_and_uses_nanbeige_fallback(show: FakeShow) -> None:
    show.default = ()
    assert _classify(NANBEIGE_BASE_MODEL)["stop"] == _DEFAULT_STOPS
    assert _classify(NANBEIGE_BASE_MODEL)["stop"] == _DEFAULT_STOPS
    assert len(show.calls) == 1


def test_cache_is_bounded_and_keeps_recently_used_keys(show: FakeShow) -> None:
    show.default = ("<model-stop>",)

    async def lookup(model: str) -> tuple[str, ...]:
        return await router._resolve_model_stops(_BASE, model)

    for index in range(32):
        assert asyncio.run(lookup(f"nanbeige:test-{index}")) == ("<model-stop>",)
    asyncio.run(lookup("nanbeige:test-0"))
    asyncio.run(lookup("nanbeige:test-32"))
    asyncio.run(lookup("nanbeige:test-0"))
    assert len(show.calls) == 33
    asyncio.run(lookup("nanbeige:test-1"))
    assert len(show.calls) == 34
    assert len(router._MODEL_SHOW_STOPS) == 32


def test_failed_lookup_retries_after_short_ttl_and_recovers(
    show: FakeShow, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(router.time, "monotonic", lambda: clock[0])
    show.default = None  # Ollama still starting.
    assert _classify(_OTHER_MODEL)["stop"] == _DEFAULT_STOPS
    clock[0] += router._MODEL_SHOW_FAILURE_TTL_SEC / 2
    assert _classify(_OTHER_MODEL)["stop"] == _DEFAULT_STOPS
    assert len(show.calls) == 1  # still cooling down

    show.default = ("<variant-stop>",)  # Ollama recovered.
    clock[0] += router._MODEL_SHOW_FAILURE_TTL_SEC / 2 + 0.01
    assert _classify(_OTHER_MODEL)["stop"] == ["}", "<variant-stop>"]
    assert len(show.calls) == 2
    # The recovered result is cached normally.
    clock[0] += 10 * router._MODEL_SHOW_FAILURE_TTL_SEC
    assert _classify(_OTHER_MODEL)["stop"] == ["}", "<variant-stop>"]
    assert len(show.calls) == 2


def test_successful_lookup_refreshes_after_ten_minutes(
    show: FakeShow, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(router.time, "monotonic", lambda: clock[0])
    show.default = ("<old-stops>",)
    assert _classify(_OTHER_MODEL)["stop"] == ["}", "<old-stops>"]

    # The tag is recreated with different stops while Hearth keeps running.
    show.default = ("<new-stops>",)
    clock[0] += router._MODEL_SHOW_SUCCESS_TTL_SEC - 1
    assert _classify(_OTHER_MODEL)["stop"] == ["}", "<old-stops>"]
    assert len(show.calls) == 1

    clock[0] += 1.01
    assert _classify(_OTHER_MODEL)["stop"] == ["}", "<new-stops>"]
    assert len(show.calls) == 2
    # The refreshed entry is cached again for another ten minutes.
    clock[0] += router._MODEL_SHOW_SUCCESS_TTL_SEC - 1
    assert _classify(_OTHER_MODEL)["stop"] == ["}", "<new-stops>"]
    assert len(show.calls) == 2


def test_success_ttl_is_ten_minutes() -> None:
    assert router._MODEL_SHOW_SUCCESS_TTL_SEC == 600.0


def test_failure_ttl_is_short() -> None:
    assert 30.0 <= router._MODEL_SHOW_FAILURE_TTL_SEC <= 60.0


def test_lookup_errors_fall_back_for_nanbeige(show: FakeShow) -> None:
    show.default = None
    assert _classify(NANBEIGE_BASE_MODEL)["stop"] == _DEFAULT_STOPS


@pytest.mark.parametrize(
    "base",
    ["http://127.0.0.2:11434", "http://127.0.0.1:11434", "http://localhost:11434", "http://[::1]:11434"],
)
def test_all_loopback_hosts_are_looked_up(show: FakeShow, base: str) -> None:
    show.default = ("<loopback-stop>",)
    assert _classify(_OTHER_MODEL, base)["stop"] == ["}", "<loopback-stop>"]
    assert show.calls == [(base, _OTHER_MODEL)]


def test_non_loopback_and_non_nanbeige_skip_show(show: FakeShow) -> None:
    assert _classify(NANBEIGE_BASE_MODEL, "http://ollama.example:11434")["stop"] == _DEFAULT_STOPS
    assert "stop" not in _classify(GPT_OSS_20B_MODEL)
    assert show.calls == []
