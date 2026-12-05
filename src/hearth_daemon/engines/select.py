"""Select the eval agent engine. Default is PydanticAI; nanobot is opt-in."""

from __future__ import annotations

import os

ENGINE_ENV = "HEARTH_EVAL_ENGINE"


def selected_engine(explicit: str | None = None) -> str:
    """Return ``pydantic`` or ``nanobot``. CLI wins over the env var. Default off."""
    if explicit is not None and explicit.strip():
        raw = explicit.strip().lower()
    else:
        raw = os.environ.get(ENGINE_ENV, "").strip().lower()
    if raw in {"", "pydantic", "default", "pydantic-ai"}:
        return "pydantic"
    if raw in {"nanobot", "nanobot-ai"}:
        return "nanobot"
    raise ValueError(
        f"Unknown eval engine {raw!r}. Use pydantic (default) or nanobot."
    )


def install_eval_engine(explicit: str | None = None) -> str:
    """Patch the eval chat function when nanobot is selected. No-op otherwise."""
    name = selected_engine(explicit)
    if name != "nanobot":
        return "pydantic"
    try:
        from hearth_daemon.engines.nanobot_adapter import install_nanobot_chat
    except ImportError as exc:
        raise RuntimeError(
            "engine=nanobot needs the optional extra, which is not in the app "
            "bundle or the default install: pip install 'hearth-daemon[nanobot]' "
            "(nanobot-ai==0.4.2)."
        ) from exc
    install_nanobot_chat()
    return "nanobot"
