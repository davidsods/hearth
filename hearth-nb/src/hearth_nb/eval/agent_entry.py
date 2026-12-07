"""nb engine hook for the shared eval harness (live Ollama via hearth_nb.app.chat).

The harness grades ``HearthEvalOutput``. ``chat()`` records tools on the hearth_nb
trace store and returns only the reply text, so this module copies that trace into
the output (including its trace id). It points nb SQLite prefs at the eval throwaway
DB, then delegates the turn to ``chat()`` (deterministic preference save, etc.).
Hermetic fixtures are read from the daemon eval stubs.
nb search/fetch in this turn never call the network: a URL with no fixture
returns a tool error, and non-loopback ``socket.connect`` is refused.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from contextlib import contextmanager
from pathlib import Path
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


def _eval_file_search_fixture_root(runtime: "EvalRuntime") -> Path:
    root = runtime.config.work_dir / "local-search-fixtures"
    root.mkdir(parents=True, exist_ok=True)
    readme = root / "README-eval-fixture.md"
    if not readme.is_file():
        readme.write_text(
            "# eval fixture README\nLocal file search nb eval roots.\n",
            encoding="utf-8",
        )
    return root


@contextmanager
def enable_eval_file_search(runtime: "EvalRuntime"):
    """Turn on nb file search for shared eval turns and scope roots to the work dir."""
    flag_key = "HEARTH_NB_FILE_SEARCH_ENABLED"
    roots_key = "HEARTH_FILE_SEARCH_ROOTS"
    prev_flag = os.environ.get(flag_key)
    prev_roots = os.environ.get(roots_key)
    fixture_root = str(_eval_file_search_fixture_root(runtime))
    os.environ[flag_key] = "1"
    if not (prev_roots or "").strip():
        os.environ[roots_key] = fixture_root
    try:
        yield
    finally:
        if prev_flag is None:
            os.environ.pop(flag_key, None)
        else:
            os.environ[flag_key] = prev_flag
        if prev_roots is None:
            os.environ.pop(roots_key, None)
        else:
            os.environ[roots_key] = prev_roots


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


def _prior_messages_from_eval_memory(runtime: EvalRuntime, chat_id: str) -> list[tuple[str, str]]:
    """Thread history seeded by the shared harness into the throwaway eval DB."""
    rows = runtime.memory.get_recent_messages(chat_id, limit=50)
    if len(rows) <= 1:
        return []
    prior: list[tuple[str, str]] = []
    for msg in rows[:-1]:
        role = msg.role if msg.role in ("user", "assistant", "system") else "user"
        prior.append((role, msg.content))
    return prior


async def run_nb_full_agent_turn(
    runtime: EvalRuntime,
    chat_id: str,
    prompt: str,
    *,
    case_timeout_sec: float,
    trace_ctx: Any | None = None,
) -> HearthEvalOutput:
    """Single-turn nb chat; unsupported cases are filtered before this runs."""
    from hearth_nb.app import chat, load_settings
    from hearth_nb.channels.telegram_approvals import approval_gate_for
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
    gate: Any = None
    previous_trace_id = ""
    hearth_db_prev = os.environ.get("HEARTH_HEARTH_DB")
    try:
        with block_non_loopback_connects(), enable_eval_file_search(runtime):
            nb_settings = load_settings()
            previous_trace_id = _newest_trace_id(nb_settings)
            os.environ["HEARTH_HEARTH_DB"] = str(runtime.db_path)
            bind_eval_web_fixtures(runtime)
            gate = approval_gate_for(nb_settings)
            prior = _prior_messages_from_eval_memory(runtime, chat_id)
            reply = await asyncio.wait_for(
                chat(
                    prompt,
                    settings=nb_settings,
                    approval_gate=gate,
                    chat_id=chat_id,
                    prior_messages=prior,
                ),
                timeout=case_timeout_sec,
            )
    except asyncio.TimeoutError:
        if trace_ctx is not None:
            trace_ctx.status = "timeout"
        raise
    finally:
        from hearth_nb.web_search_runtime import clear_eval_web_transport

        clear_eval_web_transport()
        if hearth_db_prev is None:
            os.environ.pop("HEARTH_HEARTH_DB", None)
        else:
            os.environ["HEARTH_HEARTH_DB"] = hearth_db_prev
        for key, old in prev.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

    turn = _turn_for_prompt(nb_settings, prompt, previous_trace_id)
    tools = _tool_list(turn.get("tools_invoked") if turn else None)
    trace_id = str(turn.get("trace_id") or "") if turn else ""
    reply = reply or ""
    if trace_ctx is not None:
        trace_ctx.final_reply = reply
        trace_ctx.tools_invoked = list(tools)
    if not trace_id and trace_ctx is not None:
        trace_id = str(getattr(trace_ctx, "trace_id", "") or "")
    pending = False
    try:
        pending = gate.has_pending(chat_id)
    except Exception:
        pending = False
    return HearthEvalOutput(
        reply=reply,
        tools_invoked=list(tools),
        trace_id=trace_id,
        pending_approval=pending,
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


def _is_fetch_failure(result: str) -> bool:
    low = (result or "").lower()
    if (result or "").lstrip().upper().startswith("TOOL_ERROR"):
        return True
    return any(marker in low for marker in _FETCH_FAILURE_MARKERS)


def _tool_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(name) for name in raw if name]
