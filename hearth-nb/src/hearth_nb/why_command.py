"""Deterministic Telegram ``/why`` for the last reply in a chat (HEA-111)."""

from __future__ import annotations

import os
import re
from typing import Any, Sequence
from urllib.parse import urlsplit

from hearth_nb.action_verify import ToolResultRecord, ToolStatus
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.web_citations import host_title
from hearth_nb.web_turn_context import web_turn_context_from_tool_results

HEARTH_NB_WHY_ENABLED_ENV = "HEARTH_NB_WHY_ENABLED"
WHY_TOOL_EVENT, WHY_SOURCE_EVENT, WHY_MEMORY_EVENT = "why_tool", "why_source", "why_memory"
_TELEGRAM_MAX = 3900
_HEARTH_HOME = re.compile(r"(?:~|/Users/[^/\s]+)/\.hearth(?:/[^\s]*)?", re.IGNORECASE)
_QUERY_URL = re.compile(r"https?://[^\s)]+", re.IGNORECASE)
_SOURCES_LINE = re.compile(r"^-\s+(.+?)\s+\((https?://[^)]+)\)\s*$")
_OUTCOME = {"ok": "ok", "error": "error", "skipped": "skipped", "approval_required": "approval required"}


def why_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_WHY_ENABLED_ENV)


def _domain_from_url(url: str) -> str:
    try:
        from hearth_nb.research_url_policy import normalize_research_url

        url = normalize_research_url(url)
    except (ValueError, ImportError):
        url = (url or "").strip()
    host = urlsplit(url).netloc.lower().removeprefix("www.")
    return host or "source"


def _label(text: str, *, limit: int = 160) -> str:
    from hearth_nb import tracing
    from hearth_nb.web_content_sanitize import strip_untrusted_markers_from_reply

    s = _HEARTH_HOME.sub("<home>", strip_untrusted_markers_from_reply(str(text or "").strip()))
    return tracing.truncate(redact_secrets(s), limit).strip()


def _outcome(status: ToolStatus | str, *, cause: str = "") -> str:
    key = str(status or "ok")
    return "denied" if key == "skipped" and cause == "denied" else _OUTCOME.get(key, key)


def record_why_for_completed_turn(
    *,
    user_text: str,
    tool_results: Sequence[ToolResultRecord],
    pref_store: Any | None = None,
    early_reply: bool = False,
    doc_filename: str | None = None,
) -> None:
    if not why_enabled():
        return
    from hearth_nb.preference_turn import preference_turn_enabled
    from hearth_nb.turn_policy import preference_recall_key

    recalled = preference_recall_key(user_text) if early_reply else None
    keys = (
        []
        if recalled or pref_store is None or not preference_turn_enabled()
        else [p.key for p in pref_store.list_preferences()]
    )
    record_turn_provenance(
        tool_results,
        preference_keys=keys,
        recalled_preference_key=recalled,
        document_label=doc_filename,
    )


def record_turn_provenance(
    tool_results: Sequence[ToolResultRecord],
    *,
    preference_keys: Sequence[str] | None = None,
    recalled_preference_key: str | None = None,
    document_label: str | None = None,
) -> None:
    if not why_enabled():
        return
    from hearth_nb import tracing

    seen: set[tuple[str, str]] = set()
    for key in [recalled_preference_key, *(preference_keys or ())]:
        k = str(key or "").strip()
        if k and ("preference", k) not in seen:
            seen.add(("preference", k))
            tracing.trace_event(WHY_MEMORY_EVENT, kind="preference", label=_label(k, limit=120))
    if (doc := str(document_label or "").strip()):
        tracing.trace_event(WHY_MEMORY_EVENT, kind="document", label=_label(doc, limit=120))
    for rec in tool_results:
        tool = _label(rec.name, limit=80)
        if tool:
            tracing.trace_event(
                WHY_TOOL_EVENT,
                tool=tool,
                outcome=_outcome(rec.status, cause=rec.cause),
            )
    web_ctx = web_turn_context_from_tool_results(tool_results)
    for url in web_ctx.source_urls:
        title = _label(web_ctx.source_titles.get(url) or host_title(url))
        tracing.trace_event(
            WHY_SOURCE_EVENT, domain=_domain_from_url(url), title=title or _domain_from_url(url)
        )


def _chat_refs(chat_id: int) -> list[str]:
    from hearth_nb import tracing

    return [tracing.chat_ref(f"telegram:{chat_id}"), tracing.chat_ref(f"chat:{chat_id}")]


WHY_TURN_LABEL = "why"


def _explainable(turn: dict[str, Any]) -> bool:
    return bool((turn.get("final_reply") or "").strip()) and turn.get("label") != WHY_TURN_LABEL


def _latest_reply_turn(store: Any, chat_id: int) -> dict[str, Any] | None:
    turn = store.latest_for_chat(_chat_refs(chat_id))
    if turn is None:
        return None
    if _explainable(turn):
        return turn
    for older in reversed(
        store.turns_before(str(turn.get("chat_ref") or ""), float(turn.get("started_at") or 0), 12)
    ):
        if _explainable(older):
            return older
    return None


def _record_why_turn(settings: Any, chat_id: int, reply: str) -> None:
    """Trace the /why turn itself (labelled so a later /why skips it)."""
    from hearth_nb import tracing

    try:
        with tracing.turn_trace(
            settings,
            source="hearth-nb",
            channel="telegram",
            chat_id=f"telegram:{chat_id}",
            user_message="/why",
            label=WHY_TURN_LABEL,
        ) as traced:
            traced.intent = "why"
            traced.final_reply = reply
    except Exception:
        pass


def _event_pairs(events: Sequence[dict[str, Any]], name: str, keys: tuple[str, str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for ev in events:
        if ev.get("name") != name:
            continue
        attrs = ev.get("attrs") or {}
        a, b = _label(str(attrs.get(keys[0]) or ""), limit=80), _label(str(attrs.get(keys[1]) or ""))
        if a and b and (a, b) not in seen:
            seen.add((a, b))
            out.append((a, b))
    return out


def _tools_from_trace(trace: dict[str, Any]) -> list[tuple[str, str]]:
    events = trace.get("events") or []
    tools = _event_pairs(events, WHY_TOOL_EVENT, ("tool", "outcome"))
    if tools:
        return tools
    names = trace.get("tools_invoked") or []
    span_status = {
        str((sp.get("attrs") or {}).get("tool")): ("error" if sp.get("status") == "error" else "ok")
        for sp in trace.get("spans") or []
        if sp.get("kind") == "tool" and (sp.get("attrs") or {}).get("tool")
    }
    return [(str(n), span_status.get(str(n), "ok")) for n in names if n]


def _sources_from_reply(reply: str) -> list[tuple[str, str]]:
    block = re.search(r"(?is)\nSources:\s*\n(.+)\Z", reply or "")
    if not block:
        return []
    out: list[tuple[str, str]] = []
    for line in block.group(1).splitlines():
        if (m := _SOURCES_LINE.match(line.strip())):
            out.append((_domain_from_url(m.group(2)), _label(m.group(1)) or _domain_from_url(m.group(2))))
    return out


def format_why_reply(trace: dict[str, Any]) -> str:
    events = trace.get("events") or []
    lines = [
        "Why that reply",
        "",
        f"Intent: {trace.get('intent') or '-'}",
        f"Route: tool_profile={trace.get('tool_profile') or '-'}",
        f"Model: {trace.get('model') or '-'}",
        "",
        "Tools:",
    ]
    tools = _tools_from_trace(trace)
    if tools:
        lines.extend(f"- {n} ({o})" for n, o in tools)
    else:
        lines.append("- (none)")
    sources = _event_pairs(events, WHY_SOURCE_EVENT, ("domain", "title")) or _sources_from_reply(
        str(trace.get("final_reply") or "")
    )
    lines.extend(["", "Sources:"])
    if sources:
        lines.extend(f"- {d} — {t}" for d, t in sources)
    else:
        lines.append("- (none)")
    memory = _event_pairs(events, WHY_MEMORY_EVENT, ("kind", "label"))
    lines.extend(["", "Memory:"])
    if memory:
        lines.extend(f"- {k}: {v}" for k, v in memory)
    else:
        lines.append("- (none)")
    from hearth_nb import tracing

    text = _QUERY_URL.sub(lambda m: _domain_from_url(m.group(0)), "\n".join(lines))
    return tracing.truncate(text, _TELEGRAM_MAX)


def telegram_why_reply(settings: Any, chat_id: int) -> str:
    reply = _why_reply(settings, chat_id)
    if reply:
        _record_why_turn(settings, int(chat_id), reply)
    return reply


def _why_reply(settings: Any, chat_id: int) -> str:
    from hearth_nb import tracing

    if not why_enabled():
        return ""
    if not tracing.tracing_enabled(settings):
        return "Tracing is off (HEARTH_TRACING=0), so I cannot explain a prior turn."
    rt = tracing.get_tracing(settings)
    owned = False
    store = rt.store if rt is not None else tracing.open_store_readonly(tracing.traces_db_path(settings))
    owned = rt is None and store is not None
    if store is None:
        return "No prior reply in this chat yet."
    try:
        turn = _latest_reply_turn(store, int(chat_id))
        if turn is None:
            return "No prior reply in this chat yet."
        trace = store.full_trace(str(turn["trace_id"]))
        return format_why_reply(trace) if trace else "No prior reply in this chat yet."
    finally:
        if owned:
            store.close()