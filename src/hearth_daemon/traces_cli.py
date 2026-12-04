"""Viewers for local turn traces: ``hearth-daemon traces`` and Telegram ``/traces``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from hearth_daemon import tracing

TELEGRAM_MAX_CHARS = 3900
TELEGRAM_DEFAULT_LAST = 3
TELEGRAM_MAX_LAST = 10


def _store_for(settings: Any, db: Path | None = None) -> tracing.TraceStore | None:
    path = db or tracing.traces_db_path(settings)
    return tracing.open_store_readonly(path)


def run_traces(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hearth-daemon traces",
        description="Show recent local turn traces (HEA-77). Nothing leaves this Mac.",
    )
    parser.add_argument("--last", type=int, default=10, metavar="N", help="newest N turns")
    parser.add_argument("--id", dest="trace_id", metavar="ID", help="trace id (prefix ok)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--db", type=Path, help="trace DB path (default: $HEARTH_DATA_DIR/traces.db)")
    args = parser.parse_args(argv or [])

    settings = None
    if args.db is None:
        from hearth_daemon.config import Settings

        settings = Settings()
    store = _store_for(settings, args.db)
    if store is None:
        where = args.db or tracing.traces_db_path(settings)
        print(f"No traces yet ({where} does not exist). Is HEARTH_TRACING=0?")
        return 0 if not args.trace_id else 1
    try:
        if args.trace_id:
            trace = store.full_trace(args.trace_id)
            if trace is None:
                print(f"No trace matching {args.trace_id!r}.")
                return 1
            if args.json:
                print(json.dumps(trace, indent=2, ensure_ascii=False))
            else:
                print(tracing.format_trace_detail(trace))
            return 0
        turns = store.recent_turns(max(1, args.last))
        if args.json:
            print(json.dumps(turns, indent=2, ensure_ascii=False))
        else:
            print(tracing.format_trace_list(turns))
            if turns:
                print("\nDetails: hearth-daemon traces --id <trace id>")
        return 0
    finally:
        store.close()


def telegram_owner_chat_id(settings: Any) -> int | None:
    allowed = list(getattr(settings, "telegram_allowed_chat_ids", []) or [])
    return int(allowed[0]) if allowed else None


def telegram_traces_reply(settings: Any, chat_id: int, arg_text: str) -> str | None:
    """Reply for ``/traces [N|id]``; ``None`` means "not the owner chat — stay silent"."""
    owner = telegram_owner_chat_id(settings)
    if owner is None or int(chat_id) != owner:
        return None
    if not tracing.tracing_enabled(settings):
        return "Tracing is off (HEARTH_TRACING=0)."
    rt = tracing.get_tracing(settings)
    store = rt.store if rt is not None else _store_for(settings)
    if store is None:
        return "No traces recorded yet."
    arg = (arg_text or "").strip().split()[0] if (arg_text or "").strip() else ""
    wants_last_n = (
        not arg
        or (
            arg.isdigit()
            and 1 <= int(arg) <= TELEGRAM_MAX_LAST
            and len(arg) <= len(str(TELEGRAM_MAX_LAST))
        )
    )
    if wants_last_n:
        n = int(arg) if arg else TELEGRAM_DEFAULT_LAST
        text = tracing.format_trace_list(store.recent_turns(n))
        text += "\n\n/traces <id> for one turn in detail."
    else:
        trace = store.full_trace(arg)
        if trace is None:
            return f"No trace matching {arg!r}."
        text = tracing.format_trace_detail(trace, max_field=300)
    return tracing.truncate(text, TELEGRAM_MAX_CHARS)
