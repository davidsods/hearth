"""Local diagnostics bundle (HEA-77): recent traces, redacted logs, status. Never uploaded."""

from __future__ import annotations

import argparse
import json
import platform
import time
import zipfile
from pathlib import Path
from typing import Any

from hearth_daemon import __version__, tracing

LOG_TAIL_LINES = 2000
_LOG_SUFFIXES = (".log", ".txt", ".err", ".out")


def _log_dirs(settings: Any) -> list[Path]:
    data_dir = Path(settings.data_dir)
    dirs = [data_dir / "logs", data_dir.parent / "logs"]
    seen: list[Path] = []
    for d in dirs:
        if d.is_dir() and d.resolve() not in [s.resolve() for s in seen]:
            seen.append(d)
    return seen


def _tail(path: Path, lines: int) -> str:
    try:
        data = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(data[-lines:]) + "\n"


def _safe_config(settings: Any) -> dict[str, Any]:
    keys = (
        "ollama_model",
        "ollama_num_ctx",
        "ollama_base_url",
        "channel_telegram_enabled",
        "web_research_enabled",
        "reminders_enabled",
        "tracing_enabled",
        "tracing_max_turns",
        "tracing_max_mb",
        "log_level",
    )
    return {k: getattr(settings, k, None) for k in keys}


def build_diagnostics_bundle(settings: Any, *, out_dir: Path | None = None, traces: int = 50) -> Path:
    redactor = tracing.Redactor(
        tracing._settings_secrets(settings),
        [str(c) for c in getattr(settings, "telegram_allowed_chat_ids", []) or []],
    )
    out_dir = Path(out_dir or Path(settings.data_dir) / "diagnostics")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = out_dir / f"hearth-diagnostics-{stamp}.zip"

    trace_rows: list[dict[str, Any]] = []
    store = tracing.open_store_readonly(tracing.traces_db_path(settings))
    if store is not None:
        try:
            for turn in store.recent_turns(max(1, traces)):
                full = store.full_trace(turn["trace_id"])
                if full is not None:
                    trace_rows.append(full)
        finally:
            store.close()

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # Traces are redacted when written; run them through again in case of older rows.
        zf.writestr(
            "traces.json",
            redactor.text(json.dumps(trace_rows, indent=2, ensure_ascii=False, default=str), limit=0),
        )
        zf.writestr(
            "traces.txt",
            redactor.text("\n\n".join(tracing.format_trace_detail(t) for t in trace_rows), limit=0),
        )
        for d in _log_dirs(settings):
            for path in sorted(d.iterdir()):
                if path.is_file() and path.suffix in _LOG_SUFFIXES:
                    zf.writestr(
                        f"logs/{path.name}",
                        redactor.text(_tail(path, LOG_TAIL_LINES), limit=0),
                    )
        for name in ("runtime-status.json", "status.json"):
            p = Path(settings.data_dir) / name
            if p.is_file():
                zf.writestr(name, redactor.text(p.read_text(encoding="utf-8", errors="replace"), limit=0))
        zf.writestr(
            "about.json",
            json.dumps(
                {
                    "hearth_version": __version__,
                    "python": platform.python_version(),
                    "platform": platform.platform(),
                    "created": stamp,
                    "config": _safe_config(settings),
                    "traces_included": len(trace_rows),
                },
                indent=2,
                default=str,
            ),
        )
    return out


def run_diagnostics(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hearth-daemon diagnostics",
        description="Write a local, redacted diagnostics zip (traces + logs). Nothing is uploaded.",
    )
    parser.add_argument("--out", type=Path, help="output directory (default: $HEARTH_DATA_DIR/diagnostics)")
    parser.add_argument("--traces", type=int, default=50, help="number of recent traces to include")
    args = parser.parse_args(argv or [])
    from hearth_daemon.config import Settings

    path = build_diagnostics_bundle(Settings(), out_dir=args.out, traces=args.traces)
    print(path)
    return 0
