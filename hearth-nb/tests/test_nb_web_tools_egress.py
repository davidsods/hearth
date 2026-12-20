"""Web tools preserve tool_call_id across worker threads (HEA-161)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
from pathlib import Path

import httpx
import pytest

from hearth_nb.egress import maybe_install_egress_logger, stop_egress_sampler, summarize
from hearth_nb.tools.web import ResearchWebPageTool, SearchWebTool


@pytest.fixture(autouse=True)
def _reset_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    import hearth_nb.egress_logger as egress

    stop_egress_sampler()
    monkeypatch.setattr(egress, "_hook_installed", False, raising=False)
    monkeypatch.setattr(egress, "_log_path", None, raising=False)
    monkeypatch.setattr(egress, "_hostname_lookups", set(), raising=False)
    monkeypatch.setattr(egress, "_sampler_enabled", False, raising=False)
    monkeypatch.delenv("HEARTH_EGRESS_SAMPLER_INTERVAL", raising=False)


def _connect_loopback_discard() -> None:
    sock = socket.socket()
    try:
        sock.connect(("127.0.0.1", 9))
    except OSError:
        pass
    finally:
        sock.close()


def _assert_discard_connect_carries_call_id(rows: list[dict], call_id: str) -> None:
    """The tool socket on port 9 must carry the call id.

    GitHub runners also connect to the 127.0.0.53 stub resolver. That line has
    no tool_call_id. Anything that is not loopback still fails this check.
    """
    discard = [row for row in rows if row.get("host") == "127.0.0.1" and row.get("port") == 9]
    assert discard
    assert all(row.get("tool_call_id") == call_id for row in discard)
    for row in rows:
        if row.get("kind") == "tool" or row.get("phase") in {"start", "end", "redirect"}:
            continue
        if row.get("host") == "127.0.0.1" and row.get("port") == 9:
            continue
        assert str(row.get("host") or "").startswith("127."), row


def test_search_web_propagates_tool_call_id_through_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hearth_nb.web_search_runtime as runtime

    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    assert maybe_install_egress_logger() is True

    def fake_search(query: str, *, max_results: int = 5) -> str:
        _connect_loopback_discard()
        return f"ok query={query!r}"

    monkeypatch.setattr(runtime, "search_web_sync", fake_search)
    asyncio.run(SearchWebTool().execute("hello"))

    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    starts = [r for r in rows if r.get("kind") == "tool" and r.get("phase") == "start"]
    assert starts and starts[0].get("egress_hosts")
    _assert_discard_connect_carries_call_id(rows, starts[0]["tool_call_id"])
    assert summarize(log) == 0


def test_research_web_page_propagates_tool_call_id_through_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hearth_nb.web_search_runtime as runtime

    log = tmp_path / "egress-research.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    assert maybe_install_egress_logger() is True

    from hearth_nb.web_search_runtime import HttpsFetchResult

    def fake_fetch(url: str, *, max_bytes: int = 32_000) -> HttpsFetchResult:
        _connect_loopback_discard()
        return HttpsFetchResult(ok=True, text=f"fetched {url}")

    monkeypatch.setattr(runtime, "fetch_https_page_sync_result", fake_fetch)
    asyncio.run(ResearchWebPageTool().execute("https://example.com/article"))

    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    start = next(r for r in rows if r.get("kind") == "tool" and r.get("phase") == "start")
    assert start["egress_hosts"] == ["example.com"]
    _assert_discard_connect_carries_call_id(rows, start["tool_call_id"])
    assert summarize(log) == 0


def test_research_web_page_httpx_redirect_chain_logs_redirect_and_summarize_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OS-egress proxy fetch path: per-hop redirect IPC + audit logging."""
    import hearth_nb.web_search_runtime as runtime

    log = tmp_path / "redirect-chain.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    monkeypatch.setenv("HEARTH_NB_EGRESS_PROXY_PORT", "18443")
    assert maybe_install_egress_logger() is True

    from hearth_nb.web_search_runtime import HEARTH_HTTP_USER_AGENT

    def _response_for_url(url: str) -> httpx.Response:
        if url == "https://example.com/start":
            return httpx.Response(
                302,
                request=httpx.Request("GET", url),
                headers={"location": "https://cdn.example.com/final"},
            )
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            text="<p>ok</p>",
        )

    class _MockClient:
        def __init__(self, *, follow_redirects: bool, headers: dict[str, str], **kwargs: object) -> None:
            assert follow_redirects is False
            assert headers == {"User-Agent": HEARTH_HTTP_USER_AGENT}
            del kwargs

        def __enter__(self) -> _MockClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        @contextlib.contextmanager
        def stream(self, method: str, url: str, **kwargs: object):
            assert method == "GET"
            del kwargs
            yield _response_for_url(url)

    monkeypatch.setattr(runtime.httpx, "Client", _MockClient)
    result = asyncio.run(ResearchWebPageTool().execute("https://example.com/start"))
    assert "ok" in str(result)

    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    redirect = next(r for r in rows if r.get("phase") == "redirect")
    assert redirect["from_host"] == "example.com"
    assert redirect["to_host"] == "cdn.example.com"
    start = next(r for r in rows if r.get("phase") == "start")
    call_id = str(start["tool_call_id"])
    pid = int(start["pid"])
    log.write_text(
        log.read_text(encoding="utf-8")
        + json.dumps(
            {
                "ts": redirect["ts"],
                "host": "cdn.example.com",
                "port": 443,
                "resolved": "cdn.example.com",
                "pid": pid,
                "source": "audit-hook",
                "tool_call_id": call_id,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 0


def test_web_tools_restore_egress_host_scope_after_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """user_egress_tool must end (tool_call_id unset) even when fetch/search raises."""
    from hearth_nb.egress_policy import current_tool_call_id
    import hearth_nb.web_search_runtime as runtime

    log = tmp_path / "egress-revert.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    assert maybe_install_egress_logger() is True

    def boom_search(query: str, *, max_results: int = 5) -> str:
        _connect_loopback_discard()
        raise RuntimeError("search blew up")

    async def boom_fetch(url: str):
        _connect_loopback_discard()
        raise RuntimeError("fetch blew up")

    monkeypatch.setattr(runtime, "search_web_sync", boom_search)
    monkeypatch.setattr(runtime, "fetch_https_page_result", boom_fetch)
    assert current_tool_call_id() is None
    search_out = asyncio.run(SearchWebTool().execute("cats"))
    assert current_tool_call_id() is None
    assert "TOOL_ERROR" in str(search_out)
    research_out = asyncio.run(ResearchWebPageTool().execute("https://example.com/x"))
    assert current_tool_call_id() is None
    assert "could not fetch" in str(research_out).lower() or "TOOL_ERROR" in str(research_out)

    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    ends = [r for r in rows if r.get("kind") == "tool" and r.get("phase") == "end"]
    assert len(ends) >= 2
    assert summarize(log) == 0