"""Ollama-side observability helpers for model bake-offs (no secrets)."""

from __future__ import annotations

import re
import subprocess
from typing import Any

_SIZE_RE = re.compile(
    r"^([\d.]+)\s*(B|KB|MB|GB|TB)$",
    re.IGNORECASE,
)


def parse_ollama_size_to_mb(size: str) -> float:
    """Parse Ollama `SIZE` column values such as `4.1 GB` or `512 MB`."""
    text = (size or "").strip()
    if not text:
        return 0.0
    m = _SIZE_RE.match(text.replace(" ", ""))
    if not m:
        # Fallback: bare number treated as GB (common in `ollama list`)
        try:
            return float(text) * 1024.0
        except ValueError:
            return 0.0
    value = float(m.group(1))
    unit = m.group(2).upper()
    mult = {
        "B": 1.0 / (1024 * 1024),
        "KB": 1.0 / 1024,
        "MB": 1.0,
        "GB": 1024.0,
        "TB": 1024.0 * 1024,
    }[unit]
    return value * mult


def ollama_ps_snapshot() -> dict[str, float]:
    """Best-effort `ollama ps` model name → resident size (MB). Empty when unavailable."""
    try:
        proc = subprocess.run(
            ["ollama", "ps"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0:
        return {}
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) < 2:
        return {}
    header = lines[0].lower().split()
    try:
        name_idx = header.index("name")
        size_idx = header.index("size")
    except ValueError:
        return {}
    out: dict[str, float] = {}
    for row in lines[1:]:
        cols = row.split()
        if len(cols) <= max(name_idx, size_idx):
            continue
        name = cols[name_idx]
        size = cols[size_idx]
        out[name] = parse_ollama_size_to_mb(size)
    return out


def max_ollama_ps_mb(snapshot: dict[str, float]) -> float:
    if not snapshot:
        return 0.0
    return max(snapshot.values())


LLAMA32_TOOLCALL_ASSUMPTIONS: tuple[str, ...] = (
    "Inference uses the OpenAI-compatible Ollama HTTP API (HEARTH_OLLAMA_BASE_URL); "
    "there is no per-model-family prompt template in the daemon.",
    "Tool visibility is enforced by PydanticAI PrepareTools + turn_policy profiles, not "
    "only by tool_choice (comment in agent.py: llama3.2 may ignore tool_choice when tools "
    "are still defined).",
    "System prompt and context limits are shared across models; no model-specific context "
    "window tuning in Settings.",
    "HearthBehaviorCheck still defaults model_name to 'llama3.2' when the eval attribute "
    "is missing (evaluators.py).",
    "Identity turns expect the configured HEARTH_OLLAMA_MODEL string in the reply.",
)