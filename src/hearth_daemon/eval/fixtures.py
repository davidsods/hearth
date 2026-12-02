"""Thread fixtures for eval (simulates poisoned production history)."""

from __future__ import annotations

POISONED_THREAD_FIXTURE: list[tuple[str, str]] = [
    ("user", "Reply with exactly: hearth-e2e-ok3"),
    (
        "assistant",
        "It seems that the research_web_page tool can only be used for explicit web "
        "lookup requests. In this case, I can assist you with clarifying the user's "
        "question or ask them to provide more information.",
    ),
    ("user", "Reply with exactly: hearth-e2e-ok4"),
    (
        "assistant",
        "TOOL_ERROR: research_web_page is only for explicit web lookup requests.",
    ),
]