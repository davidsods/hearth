"""HEA-358: standalone page reads stream under a byte cap and a wall-clock deadline."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest

import hearth_nb.web_search_runtime as runtime
from hearth_nb.egress import maybe_install_egress_logger, stop_egress_sampler, summarize
from hearth_nb.egress_policy import current_tool_call_id
from hearth_nb.tools.web import ResearchWebPageTool

START = "https://example.com/start"


@pytest.fixture(autouse=True)
def _reset_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    import hearth_nb.egress_logger as egress

    stop_egress_sampler()
    monkeypatch.setattr(egress, "_hook_installed", False, raising=False)
    monkeypatch.setattr(egress, "_log_path", None, raising=False)
    monkeypatch.setattr(egress, "_hostname_lookups", set(), raising=False)
    monkeypatch.setattr(egress, "_sampler_enabled", False, raising=False)
    monkeypatch.delenv("HEARTH_EGRESS_SAMPLER_INTERVAL", raising=False)
    monkeypatch.delenv("HEARTH_NB_EGRESS_PROXY_PORT", raising=False)


class _EndlessBody(httpx.SyncByteStream):
    """Streams forever; records how much was pulled and whether it was closed."""

    def __init__(self, chunk: bytes = b"a" * 1024, delay: float = 0.0) -> None:
        self.chunk = chunk
        self.delay = delay
        self.pulled = 0
        self.closed = threading.Event()

    def __iter__(self):
        # Ends on its own after 5s so a deadline regression fails fast instead of stalling CI.
        give_up = time.monotonic() + 5.0
        while not self.closed.is_set() and time.monotonic() < give_up:
            if self.delay:
                time.sleep(self.delay)
            self.pulled += len(self.chunk)
            yield self.chunk

    def close(self) -> None:
        self.closed.set()


class _ChunkedBody(httpx.SyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self.chunks = chunks

    def __iter__(self):
        yield from self.chunks


def _mock_client(monkeypatch: pytest.MonkeyPatch, handler) -> list[httpx.Request]:
    requests: list[httpx.Request] = []
    client_class = httpx.Client

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    def client(**kwargs):
        kwargs.pop("proxy", None)
        kwargs["transport"] = httpx.MockTransport(record)
        return client_class(**kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    return requests


def test_small_page_read_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_client(monkeypatch, lambda request: httpx.Response(200, text="<p>Mira Quill</p>"))
    result = runtime.fetch_https_page_sync_result(START)
    assert result.ok is True
    assert result.text == "<p>Mira Quill</p>"
    assert result.final_url == START
    assert runtime.WEB_STEP_DEADLINE.get() is None


def test_empty_page_keeps_placeholder(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_client(monkeypatch, lambda request: httpx.Response(200, content=b""))
    assert runtime.fetch_https_page_sync_result(START).text == "(empty page)"


def test_endless_body_stops_at_byte_cap_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _EndlessBody()
    _mock_client(monkeypatch, lambda request: httpx.Response(200, stream=body))
    result = runtime.fetch_https_page_sync_result(START, max_bytes=2_000)
    assert result.ok is True
    assert result.text == "a" * 2_000
    assert result.truncated
    assert body.pulled <= 2_000 * runtime._PAGE_BYTES_PER_CHAR + len(body.chunk)
    assert body.closed.is_set()


def test_multibyte_page_still_fills_character_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _EndlessBody(chunk="é".encode() * 512)
    _mock_client(monkeypatch, lambda request: httpx.Response(200, stream=body))
    result = runtime.fetch_https_page_sync_result(START, max_bytes=1_000)
    assert result.text == "é" * 1_000
    assert body.closed.is_set()


@pytest.mark.parametrize("extra", ["", "Unread tail."], ids=["exact-cap", "past-cap"])
@pytest.mark.parametrize("prefetch", [False, True], ids=["model-tool", "prefetch"])
@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
def test_https_cap_drives_disclosure_with_context_truncation_off(
    monkeypatch: pytest.MonkeyPatch, extra: str, prefetch: bool, chunked: bool,
) -> None:
    async def _run() -> None:
        from hearth_nb.action_verify import classify_tool_result
        from hearth_nb.finalize_reply import finalize_turn_reply
        from hearth_nb.integrity_hook import TurnIntegrityState
        from hearth_nb.url_prefetch import url_prefetch_user_message
        from hearth_nb.web_citations import PAGE_READ_NOTE

        monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
        monkeypatch.setenv("HEARTH_NB_URL_PREFETCH_ENABLED", "1")
        monkeypatch.setenv("HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED", "1")
        monkeypatch.setenv("HEARTH_NB_PAGE_CONTEXT_TRUNCATION_ENABLED", "0")
        monkeypatch.setenv("HEARTH_NB_FETCH_RELEVANCE_ENABLED", "0")
        opening = "The garden grows yellow roses."
        body = opening.ljust(32_000, "x")

        def handler(request):
            if chunked:
                return httpx.Response(
                    200, headers={"Transfer-Encoding": "chunked"},
                    stream=_ChunkedBody(body[:16_000].encode(), body[16_000:].encode(), b"", extra.encode()),
                )
            return httpx.Response(200, text=body + extra)

        _mock_client(monkeypatch, handler)
        prompt = f"Summarize {START}"
        tool = ResearchWebPageTool()
        state = TurnIntegrityState(user_text=prompt)
        if prefetch:
            assert await url_prefetch_user_message(
                prompt, tool_profile="all", web_research_enabled=True, integrity_state=state,
                research_tool=tool,
            ) is not None
        else:
            result = await tool.execute(START)
            state.tool_results.append(classify_tool_result(tool.name, result))

        record, = state.tool_results
        assert record.status == "ok"
        assert body in record.content
        assert "Unread tail." not in record.content
        assert record.page_truncated is bool(extra)
        reply = finalize_turn_reply(prompt, opening, tool_results=state.tool_results)
        assert (PAGE_READ_NOTE in reply) is bool(extra)

    asyncio.run(_run())


@pytest.mark.parametrize("read_error", [httpx.ReadTimeout, httpx.ReadError])
def test_post_cap_eof_peek_failure_returns_truncated_prefix(
    monkeypatch: pytest.MonkeyPatch, read_error: type[httpx.HTTPError],
) -> None:
    prefix = "Synthetic page text. ".ljust(32_000, "x")

    class InterruptedBody(httpx.SyncByteStream):
        def __iter__(self):
            yield prefix.encode()
            raise read_error("EOF peek interrupted")

    _mock_client(monkeypatch, lambda request: httpx.Response(200, stream=InterruptedBody()))
    result = runtime.fetch_https_page_sync_result(START)

    assert result.ok is True
    assert result.text == prefix
    assert result.truncated is True


def test_slow_trickle_hits_wall_clock_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "_PAGE_WALL_SECONDS", 0.3)
    # Each chunk arrives well inside the 8s inactivity timeout; only the wall clock stops it.
    body = _EndlessBody(chunk=b"a", delay=0.02)
    _mock_client(monkeypatch, lambda request: httpx.Response(200, stream=body))
    started = time.monotonic()
    result = runtime.fetch_https_page_sync_result(START)
    assert result.ok is False
    assert time.monotonic() - started < 2.0
    assert body.closed.is_set()
    assert runtime.WEB_STEP_DEADLINE.get() is None


def test_wall_clock_deadline_spans_redirect_hops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "_PAGE_WALL_SECONDS", 0.3)

    def slow_redirect(request: httpx.Request) -> httpx.Response:
        time.sleep(0.12)
        return httpx.Response(302, headers={"Location": f"{request.url}x"})

    requests = _mock_client(monkeypatch, slow_redirect)
    started = time.monotonic()
    result = runtime.fetch_https_page_sync_result(START)
    assert result.ok is False
    assert time.monotonic() - started < 2.0
    assert 1 <= len(requests) < runtime._MAX_PAGE_HOPS
    for request in requests:
        assert all(0 < value <= 0.3 for value in request.extensions["timeout"].values())


def test_shorter_outer_step_deadline_still_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _EndlessBody(chunk=b"a", delay=0.02)
    _mock_client(monkeypatch, lambda request: httpx.Response(200, stream=body))
    outer = time.monotonic() + 0.2
    token = runtime.WEB_STEP_DEADLINE.set(outer)
    try:
        started = time.monotonic()
        assert runtime.fetch_https_page_sync_result(START).ok is False
        assert time.monotonic() - started < 1.5
        assert runtime.WEB_STEP_DEADLINE.get() == outer
    finally:
        runtime.WEB_STEP_DEADLINE.reset(token)


def _header_trickle_server() -> tuple[socket.socket, list[bytes]]:
    """Accepts one connection and drips header lines (each well inside the read timeout)."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    received: list[bytes] = []

    def serve() -> None:
        conn, _ = server.accept()
        with conn:
            received.append(conn.recv(65536))
            give_up = time.monotonic() + 5.0
            try:
                conn.sendall(b"HTTP/1.1 200 OK\r\n")
                while time.monotonic() < give_up:
                    conn.sendall(b"X-Slow: a\r\n")
                    time.sleep(0.02)
            except OSError:
                return

    threading.Thread(target=serve, daemon=True).start()
    return server, received


@pytest.mark.parametrize("proxy", [False, True])
def test_header_trickle_hits_wall_clock_deadline(monkeypatch: pytest.MonkeyPatch, proxy: bool) -> None:
    monkeypatch.setattr(runtime, "_PAGE_WALL_SECONDS", 0.3)
    server, received = _header_trickle_server()
    port = server.getsockname()[1]
    if proxy:
        monkeypatch.setenv("HEARTH_NB_EGRESS_PROXY_PORT", str(port))
        url = "http://example.com/start"
    else:
        # Test-only: pin the vetted peer to the local trickle server.
        monkeypatch.setattr(runtime, "_public_page_peers", lambda url: ["127.0.0.1"])
        url = f"http://example.com:{port}/start"
    try:
        started = time.monotonic()
        result = runtime.fetch_https_page_sync_result(url)
        assert result.ok is False
        assert time.monotonic() - started < 2.0
        assert received and b"accept-encoding: identity" in received[0].lower()
    finally:
        server.close()


def test_compressed_body_is_refused_not_inflated(monkeypatch: pytest.MonkeyPatch) -> None:
    import gzip

    # stream= keeps httpx from inflating up front; the fetcher must refuse before reading.
    body = _EndlessBody(chunk=gzip.compress(b"a" * 1_000_000))
    _mock_client(
        monkeypatch,
        lambda request: httpx.Response(200, stream=body, headers={"Content-Encoding": "gzip"}),
    )
    assert runtime.fetch_https_page_sync_result(START).ok is False
    assert body.pulled == 0
    assert body.closed.is_set()


def test_byte_cap_binds_when_bytes_decode_to_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    # ISO-2022-JP shift sequences decode to no characters, so only the byte cap can stop this.
    body = _EndlessBody(chunk=b"\x1b(B" * 300)
    _mock_client(
        monkeypatch,
        lambda request: httpx.Response(200, stream=body, headers={"Content-Type": "text/html; charset=iso-2022-jp"}),
    )
    started = time.monotonic()
    result = runtime.fetch_https_page_sync_result(START, max_bytes=1_000)
    assert time.monotonic() - started < 2.0
    assert result.text == "(empty page)"
    cap = 1_000 * runtime._PAGE_BYTES_PER_CHAR
    # Stops on the chunk that reaches the cap; never pulls another one.
    assert body.pulled == -(-cap // len(body.chunk)) * len(body.chunk)
    assert body.closed.is_set()


class _PrefixedEndlessBody(_EndlessBody):
    def __init__(self, prefix: bytes, chunk: bytes) -> None:
        super().__init__(chunk=chunk)
        self.prefix = prefix

    def __iter__(self):
        self.pulled += len(self.prefix)
        yield self.prefix
        yield from super().__iter__()


def test_cap_inside_a_codepoint_is_not_flushed_as_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    # UTF-16 BOM (2 bytes, 0 chars) then 4-byte chars: the cap lands mid-codepoint.
    emoji = "\N{GRINNING FACE}"
    body = _PrefixedEndlessBody(prefix=b"\xff\xfe", chunk=emoji.encode("utf-16-le") * 4)
    _mock_client(
        monkeypatch,
        lambda request: httpx.Response(200, stream=body, headers={"Content-Type": "text/plain; charset=utf-16"}),
    )
    result = runtime.fetch_https_page_sync_result(START, max_bytes=3)
    assert result.text == emoji * 2
    assert "\ufffd" not in result.text
    assert body.pulled == 2 + 16  # prefix plus the one chunk that crossed the 12-byte cap
    assert body.closed.is_set()


def test_body_ending_on_partial_codepoint_flushes_at_eof(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_client(monkeypatch, lambda request: httpx.Response(200, content=b"ok\xe2\x82"))
    assert runtime.fetch_https_page_sync_result(START).text == "ok\ufffd"


def test_proxy_permit_span_closes_after_deadline_abort(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb import egress_enforce, egress_proxy_client

    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.setattr(runtime, "_PAGE_WALL_SECONDS", 0.3)
    monkeypatch.setattr(egress_enforce, "egress_enforce_enabled", lambda: True)
    monkeypatch.setattr(egress_enforce, "_proxy_ipc_enabled", lambda: True)
    monkeypatch.setattr(egress_enforce, "_pin_hosts", lambda hosts: frozenset())
    opened: list[str] = []
    closed: list[str] = []

    def span_open_tool(span_id, tool, hosts):
        opened.append(span_id)
        return True

    def span_close(span_id):
        closed.append(span_id)
        return True

    monkeypatch.setattr(egress_proxy_client, "span_open_tool", span_open_tool)
    monkeypatch.setattr(egress_proxy_client, "span_redirect", lambda span_id, host: True)
    monkeypatch.setattr(egress_proxy_client, "span_close", span_close)
    server, received = _header_trickle_server()
    monkeypatch.setenv("HEARTH_NB_EGRESS_PROXY_PORT", str(server.getsockname()[1]))
    try:
        started = time.monotonic()
        out = asyncio.run(ResearchWebPageTool().execute(START))
        assert time.monotonic() - started < 2.0
    finally:
        server.close()
    assert "could not fetch" in str(out).lower() or "TOOL_ERROR" in str(out)
    assert received and received[0].startswith(b"CONNECT example.com:443")
    assert opened and closed == opened
    assert current_tool_call_id() is None


def test_identity_encoding_requested_on_every_hop(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/final"})
        return httpx.Response(200, text="done")

    requests = _mock_client(monkeypatch, handler)
    assert runtime.fetch_https_page_sync_result(START).text == "done"
    assert [r.headers["accept-encoding"] for r in requests] == ["identity", "identity"]


def test_redirect_response_closed_before_redirect_bookkeeping(monkeypatch: pytest.MonkeyPatch) -> None:
    redirect_body = _EndlessBody()
    seen: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "https://cdn.example.com/final"}, stream=redirect_body)
        return httpx.Response(200, text="done")

    def log_redirect(tool: str, from_host: str, to_host: str) -> None:
        seen.append(redirect_body.closed.is_set())

    _mock_client(monkeypatch, handler)
    monkeypatch.setattr(runtime, "log_tool_redirect", log_redirect)
    assert runtime.fetch_https_page_sync_result(START).text == "done"
    assert seen == [True]
    assert redirect_body.pulled == 0


def test_declared_charset_still_decodes(monkeypatch: pytest.MonkeyPatch) -> None:
    body = "こんにちは世界".encode("iso2022_jp")
    _mock_client(
        monkeypatch,
        lambda request: httpx.Response(200, content=body, headers={"Content-Type": "text/html; charset=iso-2022-jp"}),
    )
    assert runtime.fetch_https_page_sync_result(START, max_bytes=5).text == "こんにちは"


def test_http_error_status_still_maps_after_streaming(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _EndlessBody()
    _mock_client(monkeypatch, lambda request: httpx.Response(404, stream=body))
    result = runtime.fetch_https_page_sync_result(START)
    assert (result.ok, result.status_code) == (False, 404)
    assert body.closed.is_set()


def test_redirect_to_private_host_still_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _mock_client(
        monkeypatch, lambda request: httpx.Response(302, headers={"Location": "http://127.0.0.1/admin"})
    )
    result = runtime.fetch_https_page_sync_result(START)
    assert (result.ok, result.status_code) == (False, 302)
    assert [str(r.url) for r in requests] == [START]


def test_aborted_page_read_closes_egress_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "hea358-egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.setattr(runtime, "_PAGE_WALL_SECONDS", 0.3)
    assert maybe_install_egress_logger() is True
    body = _EndlessBody(chunk=b"a", delay=0.02)
    _mock_client(monkeypatch, lambda request: httpx.Response(200, stream=body))

    out = asyncio.run(ResearchWebPageTool().execute(START))
    assert "could not fetch" in str(out).lower() or "TOOL_ERROR" in str(out)
    assert current_tool_call_id() is None
    assert body.closed.is_set()
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    phases = [r.get("phase") for r in rows if r.get("kind") == "tool"]
    assert phases.count("start") == phases.count("end") >= 1
    assert summarize(log) == 0
