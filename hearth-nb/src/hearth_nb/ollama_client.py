"""Local Ollama helpers used by hearth-nb runtime (subset of hearth_daemon.ollama_client)."""

from __future__ import annotations


class OllamaUnavailableError(RuntimeError):
    """Raised when the local Ollama endpoint cannot be reached or is unhealthy."""


def _ollama_root(base_url: str) -> str:
    """Derive Ollama's native root (…:11434) from the OpenAI-compatible base (…/v1)."""
    return base_url.rstrip("/").removesuffix("/v1")