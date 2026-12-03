"""Load and compose the default Hearth system prompt (HEA-38)."""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from hearth_daemon import PRODUCT_NAME

if TYPE_CHECKING:
    from hearth_daemon.config import Settings
    from hearth_daemon.memory import MemoryStore
    from hearth_daemon.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)

PROMPT_VERSION = "system_v1"
_TEMPLATE_NAME = "system_v1.md"

# Preferences shown first in person context (within budget).
_PERSON_CONTEXT_PRIORITY_KEYS = ("preferred_name", "name", "timezone")

# ~4 chars per token heuristic for budget docs and logging (HEA-42 will refine).
CHARS_PER_TOKEN_ESTIMATE = 4

# Static + dynamic system text target for default 4k context (80% headroom for history/tools).
SYSTEM_PROMPT_CHAR_BUDGET = 6_000


def _repo_prompt_path() -> Path:
    """``prompts/system_v1.md`` at repo root (editable install)."""
    return Path(__file__).resolve().parents[3] / "prompts" / _TEMPLATE_NAME


def _bundled_prompt_path() -> Path:
    """Same tree as this module (wheel force-include)."""
    return Path(__file__).resolve().parent / _TEMPLATE_NAME


@lru_cache(maxsize=1)
def load_system_prompt_template() -> str:
    """Return the static markdown body (layers 1–4 policy)."""
    for path in (_repo_prompt_path(), _bundled_prompt_path()):
        if path.is_file():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return text
    raise FileNotFoundError(
        f"Hearth system prompt {_TEMPLATE_NAME} not found under prompts/ or package"
    )


def format_runtime_block(settings: Settings) -> str:
    """Authoritative identity + model line (layer 1 runtime)."""
    return (
        f"Runtime (authoritative): {PRODUCT_NAME} on this Mac. Local Ollama model "
        f"{settings.ollama_model!r} (OpenAI-compatible API at {settings.ollama_base_url}). "
        "Answer identity and model questions using this line only — never search the web for it."
    )


def format_working_tools_block(settings: Settings) -> str:
    """Layer 2: only catalog ``real`` tools the model may see this session."""
    from hearth_daemon.tools.catalog import HEARTH_TOOL_CATALOG, tool_name_offered_to_model

    names: list[str] = []
    for entry in HEARTH_TOOL_CATALOG:
        if entry.status != "real":
            continue
        if not tool_name_offered_to_model(entry.name):
            continue
        if not settings.web_research_enabled and entry.name in (
            "search_web",
            "research_web_page",
        ):
            continue
        names.append(entry.name)
    lines = "\n".join(f"- {n}" for n in names)
    return f"Working tools (only these may be offered when needed):\n{lines}"


def format_user_context_block(
    memory: MemoryStore,
    *,
    max_chars: int = 1_200,
) -> str:
    """
    Layer 4: name, timezone, and other approved preference facts within a char budget.

    HEA-41 hook: when ``MemoryStore.format_approved_facts_block`` exists, its output
    is prepended (approved memory beyond preferences) without importing HEA-41 code.
    """
    chunks: list[str] = []
    remaining = max_chars

    hook = getattr(memory, "format_approved_facts_block", None)
    if callable(hook):
        try:
            extra = hook(max_chars=max(0, remaining // 2))
        except TypeError:
            extra = hook()
        if extra and extra.strip():
            block = extra.strip()
            chunks.append(block)
            remaining -= len(block) + 1

    prefs = {p.key: p.value for p in memory.list_preferences()}
    priority_lines: list[str] = []
    for key in _PERSON_CONTEXT_PRIORITY_KEYS:
        if key in prefs:
            priority_lines.append(f"- {key}: {prefs[key]}")

    if priority_lines:
        block = "Person context (approved durable facts):\n" + "\n".join(priority_lines)
        chunks.append(block)

    if not chunks:
        return "Person context: (none yet — use save_preference when the user asks to remember something.)"
    return "\n\n".join(chunks)


def estimate_token_count(char_count: int) -> int:
    """Rough token estimate for logging and budget tables."""
    if char_count <= 0:
        return 0
    return (char_count + CHARS_PER_TOKEN_ESTIMATE - 1) // CHARS_PER_TOKEN_ESTIMATE


def estimate_system_prompt_chars(
    settings: Settings,
    memory: MemoryStore,
    skills: SkillRegistry,
) -> int:
    """Sum static template and dynamic blocks (excludes pydantic-ai tool JSON schemas)."""
    parts = [
        load_system_prompt_template(),
        format_runtime_block(settings),
        format_working_tools_block(settings),
        format_user_context_block(memory),
        f"Known preferences (durable):\n{memory.format_preferences_block()}",
        f"Enabled skills:\n{skills.format_enabled_skills_block()}",
    ]
    return sum(len(p) for p in parts)


def log_prompt_version_loaded() -> None:
    logger.info("Hearth system prompt version=%s", PROMPT_VERSION)