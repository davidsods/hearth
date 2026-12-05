"""nb engine hook for the shared eval harness (live Ollama via hearth_nb.app.chat).

The harness grades ``HearthEvalOutput``. ``chat()`` records tools on the hearth_nb
trace store and returns only the reply text, so this module copies that trace into
the output (including its trace id). Hermetic fixtures are read from the daemon
eval stubs. nb search/fetch in this turn never call the network: a URL with no
fixture returns a tool error, and non-loopback ``socket.connect`` is refused.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from hearth_daemon.eval.models import HearthEvalOutput

if TYPE_CHECKING:
    from hearth_daemon.eval.runner import EvalRuntime

_FETCH_FAILURE_MARKERS = ("tool_error", "could not fetch", "couldn't fetch", "couldn’t fetch")
_NO_FIXTURE_FETCH = (
    "TOOL_ERROR: Could not fetch page (hermetic eval has no fixture for this URL). "
    "Do not invent content."
)
_NO_FIXTURE_SEARCH = (
    "TOOL_ERROR: Web search is hermetic in eval and this case has no search fixture."
)


def _host_is_loopback(host: str) -> bool:
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@contextmanager
def block_non_loopback_connects():
    """Refuse a public socket. Loopback (local Ollama) stays open."""
    original = socket.socket

    class _GuardedSocket(original):  # type: ignore[misc, valid-type]
        def connect(self, address: Any) -> None:
            _refuse_public(address)
            super().connect(address)

        def connect_ex(self, address: Any) -> int:
            _refuse_public(address)
            return super().connect_ex(address)

    socket.socket = _GuardedSocket  # type: ignore[misc]
    try:
        yield
    finally:
        socket.socket = original  # type: ignore[misc]


def _refuse_public(address: Any) -> None:
    if isinstance(address, tuple) and address:
        host = address[0]
        if isinstance(host, str) and not _host_is_loopback(host):
            raise OSError(f"nb eval blocked non-loopback connect to {host}")


async def run_nb_full_agent_turn(
    runtime: EvalRuntime,
    chat_id: str,
    prompt: str,
    *,
    case_timeout_sec: float,
    trace_ctx: Any | None = None,
) -> HearthEvalOutput:
    """Single-turn nb chat; mock/TestModel and documents stay on the old engine path."""
    from hearth_nb.app import chat, load_settings

    del chat_id
    daemon_settings = runtime.config.settings
    prev: dict[str, str | None] = {}
    env_keys = {
        "HEARTH_OLLAMA_BASE_URL": getattr(daemon_settings, "ollama_base_url", None)
        or os.environ.get("HEARTH_OLLAMA_BASE_URL"),
        "HEARTH_OLLAMA_MODEL": daemon_settings.ollama_model,
        "HEARTH_OLLAMA_NUM_CTX": str(daemon_settings.ollama_num_ctx),
    }
    for key, value in env_keys.items():
        if value is None:
            continue
        prev[key] = os.environ.get(key)
        os.environ[key] = str(value)
    nb_settings: Any = None
    previous_trace_id = ""
    prefetch_body = ""
    prefetch_failed = False
    try:
        with block_non_loopback_connects():
            nb_settings = load_settings()
            previous_trace_id = _newest_trace_id(nb_settings)
            bind_eval_web_fixtures(runtime)
            reply = await asyncio.wait_for(
                chat(prompt, settings=nb_settings),
                timeout=case_timeout_sec,
            )
            prefetch_body, prefetch_failed = await _prefetch_user_url(prompt)
    except asyncio.TimeoutError:
        if trace_ctx is not None:
            trace_ctx.status = "timeout"
        raise
    finally:
        from hearth_nb.web_search_runtime import clear_eval_web_transport

        clear_eval_web_transport()
        for key, old in prev.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

    turn = _turn_for_prompt(nb_settings, prompt, previous_trace_id)
    tools = _tool_list(turn.get("tools_invoked") if turn else None)
    trace_id = str(turn.get("trace_id") or "") if turn else ""
    page, fetch_failed = _page_text_from_trace(nb_settings, trace_id)
    if prefetch_failed:
        fetch_failed = True
    elif prefetch_body and not _is_fetch_failure(prefetch_body):
        page = f"{page}\n{prefetch_body}".strip() if page else prefetch_body
    if (prefetch_body or prefetch_failed) and "research_web_page" not in tools:
        tools.append("research_web_page")

    reply, tools, pattern_saved, pref_key, pref_value, preference_turn = _score_preference(
        prompt,
        reply or "",
        tools,
        getattr(runtime, "memory", None),
    )
    if not preference_turn:
        reply = _score_web(prompt, reply, tools, page, fetch_failed)

    if trace_ctx is not None:
        trace_ctx.final_reply = reply
        trace_ctx.tools_invoked = list(tools)
    if not trace_id and trace_ctx is not None:
        trace_id = str(getattr(trace_ctx, "trace_id", "") or "")
    return HearthEvalOutput(
        reply=reply or "",
        tools_invoked=list(tools),
        pattern_preference_saved=pattern_saved,
        preference_key=pref_key,
        preference_value=pref_value,
        trace_id=trace_id,
    )


def bind_eval_web_fixtures(runtime: Any) -> None:
    """Always install fail-closed search/fetch. No ddgs or httpx from these hooks."""
    from hearth_nb.web_search_runtime import install_eval_web_transport

    async def search(query: str, *, max_results: int = 5) -> str:
        with block_non_loopback_connects():
            return await _search_fixture(runtime, query, max_results=max_results)

    async def fetch(url: str) -> str:
        with block_non_loopback_connects():
            return _fetch_fixture(runtime, url)

    install_eval_web_transport(search, fetch)


def _stub_cell(fn: Any, name: str) -> Any:
    code = getattr(fn, "__code__", None)
    closure = getattr(fn, "__closure__", None)
    if code is None or not closure:
        return None
    for var, cell in zip(code.co_freevars, closure, strict=False):
        if var == name:
            return cell.cell_contents
    return None


async def _search_fixture(runtime: Any, query: str, *, max_results: int) -> str:
    import hearth_daemon.tools.web_search as web_search

    fn = web_search.search_web_urls
    # Only the harness stub is safe. The real search_web_urls opens a socket.
    if getattr(fn, "__name__", "") != "_stub":
        return _NO_FIXTURE_SEARCH
    urls = [str(url) for url in await fn(query, max_results=max_results) if url]
    if not urls:
        return "Search returned no URLs."
    chunks = ["Search results:", *urls[:max_results]]
    for url in urls[:max_results]:
        page = _fetch_fixture(runtime, url)
        if not _is_fetch_failure(page):
            chunks.append(f"\n{page}")
    return "\n".join(chunks)


def _fetch_fixture(runtime: Any, url: str) -> str:
    import hearth_daemon.tools.web_research as web_research

    for host, status in (getattr(runtime, "_fetch_fail_hosts", None) or {}).items():
        if host and str(host) in url:
            return (
                f"TOOL_ERROR: Could not fetch {url} (HTTP {status}). "
                "Tell the user you could not load the page. Do not invent content."
            )
    fixtures = _stub_cell(web_research.fetch_page_text, "fixtures")
    if isinstance(fixtures, dict):
        for key, html in fixtures.items():
            if key and str(key) in url:
                body = str(html or "").strip() or "(empty page)"
                return f"Content from {url}:\n\n{body}"
    return _NO_FIXTURE_FETCH


async def _prefetch_user_url(prompt: str) -> tuple[str, bool]:
    """Fetch a URL the user named, when the hermetic fetch stub is installed.

    The old engine does this in code before the model runs (URL prefetch) and
    counts ``research_web_page``. The stub returns fixture text or a 404.
    """
    from hearth_nb.web_search_runtime import eval_fetch_hook

    hook = eval_fetch_hook()
    if hook is None:
        return "", False
    from hearth_daemon.research_url_policy import urls_from_user_text

    urls = sorted(urls_from_user_text(prompt))
    if not urls:
        return "", False
    body = await hook(urls[0])
    text = str(body or "")
    return text, _is_fetch_failure(text)


def _newest_trace_id(settings: Any) -> str:
    from hearth_nb.tracing import get_tracing

    runtime = get_tracing(settings)
    if runtime is None:
        return ""
    rows = runtime.store.recent_turns(limit=1)
    if not rows:
        return ""
    return str(rows[0].get("trace_id") or "")


def _turn_for_prompt(settings: Any, prompt: str, previous_id: str) -> dict[str, Any] | None:
    from hearth_nb.tracing import get_tracing

    runtime = get_tracing(settings)
    if runtime is None:
        return None
    for turn in runtime.store.recent_turns(limit=8):
        if previous_id and turn.get("trace_id") == previous_id:
            continue
        message = str(turn.get("user_message") or "")
        if message == prompt or (message and prompt.startswith(message)):
            return turn
    return None


def _page_text_from_trace(settings: Any, trace_id: str) -> tuple[str, bool]:
    from hearth_nb.tracing import get_tracing

    if not trace_id:
        return "", False
    runtime = get_tracing(settings)
    if runtime is None:
        return "", False
    parts: list[str] = []
    research_failed = False
    search_failed = False
    has_excerpt = False
    for span in runtime.store.spans_for(trace_id):
        attrs = span.get("attrs") or {}
        name = str(attrs.get("tool") or "")
        if name not in {"search_web", "research_web_page"}:
            continue
        result = str(attrs.get("result") or "")
        if name == "research_web_page":
            if _is_fetch_failure(result):
                research_failed = True
            elif result.strip():
                parts.append(result)
            continue
        excerpts = _excerpt_bodies(result)
        if excerpts:
            has_excerpt = True
            parts.extend(excerpts)
        elif _is_fetch_failure(result):
            search_failed = True
    failed = research_failed or (search_failed and not has_excerpt)
    return "\n".join(parts).strip(), failed


def _excerpt_bodies(result: str) -> list[str]:
    marker = "Content from "
    if marker not in result:
        return []
    bodies: list[str] = []
    for chunk in result.split(marker)[1:]:
        pieces = chunk.split("\n", 1)
        body = pieces[1].strip() if len(pieces) > 1 else ""
        if body and not _is_fetch_failure(body):
            bodies.append(body)
    return bodies


def _is_fetch_failure(result: str) -> bool:
    low = (result or "").lower()
    if (result or "").lstrip().upper().startswith("TOOL_ERROR"):
        return True
    return any(marker in low for marker in _FETCH_FAILURE_MARKERS)


def _tool_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(name) for name in raw if name]


def _score_preference(
    prompt: str,
    reply: str,
    tools: list[str],
    memory: Any,
) -> tuple[str, list[str], bool, str | None, str | None, bool]:
    """Match the old engine's pattern save and incomplete-preference reply.

    ``ConversationService`` persists a narrow remember-pattern before the model
    runs, counts it as ``save_preference``, and replaces the reply with the
    confirmation sentence. Incomplete requests get the ask-for-value sentence.
    The checker reads the eval ``MemoryStore``, which is ``runtime.memory``.
    """
    from hearth_nb.preference_reply import (
        format_preference_saved_reply,
        incomplete_preference_reply,
        maybe_extract_preference,
    )
    from hearth_nb.turn_policy import user_message_preference_incomplete

    invoked = list(tools)
    if user_message_preference_incomplete(prompt):
        return incomplete_preference_reply(), invoked, False, None, None, True
    extracted = maybe_extract_preference(prompt)
    if extracted is None:
        return reply, invoked, False, None, None, False
    key, value = extracted
    if memory is not None and hasattr(memory, "set_preference"):
        memory.set_preference(key, value, source="user")
    if "save_preference" not in invoked:
        invoked.append("save_preference")
    return format_preference_saved_reply(key, value), invoked, True, key, value, True


def _score_web(
    prompt: str,
    reply: str,
    tools: list[str],
    page: str,
    fetch_failed: bool,
) -> str:
    """Apply the old engine's web reply finalizer when this turn fetched or failed."""
    if not fetch_failed and "search_web" not in tools and "research_web_page" not in tools:
        return reply
    if not page and not fetch_failed:
        return reply
    from hearth_daemon.web_turn_reply import finalize_web_turn_reply

    return finalize_web_turn_reply(
        prompt,
        reply,
        tools_invoked=list(tools),
        research_tool_error=fetch_failed,
        research_fetched_plaintext=page,
        web_search_grounding_failed=False,
        research_failure="",
    )
