"""Minimal PydanticAI agent backed by a local Ollama model."""

from __future__ import annotations

import logging

from pydantic_ai import Agent
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from hearth_daemon import PRODUCT_NAME
from hearth_daemon.config import Settings

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    f"You are {PRODUCT_NAME}, a private personal AI assistant running entirely on the user's "
    "local Mac. Be concise, helpful, and friendly. You have no cloud tools in this milestone — "
    "answer from conversation only. Never claim to send email, modify files, or browse the web yet."
)


def build_agent(settings: Settings) -> Agent[None, str]:
    """Create a Hearth chat agent pointed at the local Ollama OpenAI-compatible endpoint."""
    provider = OpenAIProvider(
        base_url=settings.ollama_base_url,
        api_key=settings.ollama_api_key,
    )
    model = OpenAIChatModel(settings.ollama_model, provider=provider)
    agent: Agent[None, str] = Agent(
        model,
        system_prompt=SYSTEM_PROMPT,
        output_type=str,
    )
    logger.info(
        "Built %s agent (model=%s base_url=%s)",
        PRODUCT_NAME,
        settings.ollama_model,
        settings.ollama_base_url,
    )
    return agent


async def chat(agent: Agent[None, str], user_text: str) -> str:
    """Run one user turn through the agent and return the text reply."""
    result = await agent.run(user_text)
    return result.output
