"""Local Ollama health checks via the OpenAI-compatible HTTP API."""

from __future__ import annotations

import logging

import httpx

from hearth_daemon.config import Settings

logger = logging.getLogger(__name__)


class OllamaUnavailableError(RuntimeError):
    """Raised when the local Ollama endpoint cannot be reached or is unhealthy."""


def _ollama_root(base_url: str) -> str:
    """Derive Ollama's native root (…:11434) from the OpenAI-compatible base (…/v1)."""
    return base_url.rstrip("/").removesuffix("/v1")


async def check_ollama(settings: Settings, *, timeout: float = 5.0) -> None:
    """
    Verify that local Ollama is reachable and (best-effort) that the configured model exists.

    Does not call any cloud LLM endpoint.
    """
    root = _ollama_root(settings.ollama_base_url)
    tags_url = f"{root}/api/tags"
    logger.info("Checking Ollama at %s (model=%s)", root, settings.ollama_model)

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(tags_url)
            response.raise_for_status()
            payload = response.json()
    except httpx.HTTPError as exc:
        raise OllamaUnavailableError(
            f"Cannot reach local Ollama at {root}. "
            "Install/start Ollama on this machine, then retry. "
            f"Detail: {exc}"
        ) from exc

    models = payload.get("models") or []
    names = {str(m.get("name", "")) for m in models if isinstance(m, dict)}
    # Ollama tags look like "llama3.2:latest"; accept exact or tag-prefix matches.
    wanted = settings.ollama_model
    wanted_base = wanted.split(":", 1)[0]
    matched = any(
        name == wanted or name.startswith(f"{wanted_base}:") or name.split(":", 1)[0] == wanted_base
        for name in names
        if name
    )
    if names and not matched:
        # Soft warning — agent run will fail clearly if the model is truly missing.
        logger.warning(
            "Configured model %r not clearly listed in Ollama tags (%d models). "
            "Pull it with: ollama pull %s",
            wanted,
            len(names),
            wanted,
        )
    else:
        logger.info("Ollama is healthy (%d local model(s) listed)", len(names))
