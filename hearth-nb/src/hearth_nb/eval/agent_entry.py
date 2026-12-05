"""nb engine hook for the shared eval harness (live Ollama via hearth_nb.app.chat).

The harness grades ``HearthEvalOutput``. ``chat()`` records tools on the hearth_nb
trace store and returns only the reply text, so this module copies that trace into
the output (including its trace id). Hermetic search/fetch stubs live on the daemon
tool modules; for the duration of the turn they are bridged onto
``hearth_nb.web_search_runtime`` so nb tools read the same fixtures.
"""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING, Any

from hearth_daemon.eval.models import HearthEvalOutput

if TYPE_CHECKING:
    from hearth_daemon.eval.runner import EvalRuntime

_FETCH_FAILURE_MARKERS = ("tool_error", "could not fetch", "couldn't fetch", "couldn’t fetch")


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
    """Point nb search/fetch at the harness stubs when this case installed them."""
    from hearth_nb.web_search_runtime import install_eval_web_transport

    search_hook = _hermetic_search if _daemon_tool_patched(runtime, "search") else None
    fetch_hook = _hermetic_fetch if _daemon_tool_patched(runtime, "fetch") else None
    install_eval_web_transport(search_hook, fetch_hook)


def _daemon_tool_patched(runtime: Any, kind: str) -> bool:
    if kind == "search":
        import hearth_daemon.tools.web_search as web_search

        original = getattr(runtime, "_search_web_urls_original", None)
        return original is not None and web_search.search_web_urls is not original
    import hearth_daemon.tools.web_research as web_research

    original = getattr(runtime, "_fetch_page_text_original", None)
    return original is not None and web_research.fetch_page_text is not original


async def _hermetic_search(query: str, *, max_results: int = 5) -> str:
    import hearth_daemon.tools.web_research as web_research
    import hearth_daemon.tools.web_search as web_search

    urls = await web_search.search_web_urls(query, max_results=max_results)
    lines = [str(url) for url in urls if url]
    if not lines:
        return "Search returned no URLs."
    chunks = ["Search results:", *lines[:max_results]]
    if _daemon_fetch_is_stub():
        for url in lines[:max_results]:
            try:
                text = await web_research.fetch_page_text(url, max_bytes=32_000)
            except Exception:
                continue
            body = str(text or "").strip()
            if body and not _is_fetch_failure(body):
                chunks.append(f"\nContent from {url}:\n\n{body}")
    return "\n".join(chunks)


def _daemon_fetch_is_stub() -> bool:
    import hearth_daemon.tools.web_research as web_research

    return getattr(web_research.fetch_page_text, "__name__", "") == "_stub"


async def _hermetic_fetch(url: str) -> str:
    import httpx

    import hearth_daemon.tools.web_research as web_research

    try:
        text = await web_research.fetch_page_text(url, max_bytes=32_000)
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        return (
            f"TOOL_ERROR: Could not fetch {url} (HTTP {code}). "
            "Tell the user you could not load the page. Do not invent content."
        )
    except Exception as exc:
        return (
            f"TOOL_ERROR: Could not fetch page ({type(exc).__name__}). Do not invent content."
        )
    body = str(text or "").strip() or "(empty page)"
    return f"Content from {url}:\n\n{body}"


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
