"""PydanticAI agent with memory retrieval and approval-gated tools."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from pydantic_ai import Agent, RunContext
from pydantic_ai.capabilities import PrepareTools
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from hearth_daemon import PRODUCT_NAME
from hearth_daemon.approvals import ApprovalGate, ImpactTag
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore, ThreadMessage
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.model_observability import (
    log_ollama_turn_context,
    log_ollama_turn_usage,
)
from hearth_daemon.thread_history import model_history_char_count
from hearth_daemon.preference_save import preference_value_in_user_message
from hearth_daemon.prompts.loader import (
    load_system_prompt_template,
    format_runtime_block,
    format_user_context_block,
    format_working_tools_block,
    log_prompt_version_loaded,
)
from hearth_daemon.tool_prepare import ToolProfile, prepare_hearth_tools

logger = logging.getLogger(__name__)


@dataclass
class AgentDeps:
    """Per-turn dependencies injected into tools."""

    memory: MemoryStore
    approvals: ApprovalGate
    skills: SkillRegistry
    chat_id: str
    settings: Settings | None = None
    user_turn_text: str = ""
    tool_profile: ToolProfile = "all"
    tool_allowlist: frozenset[str] | None = None
    turn_intent: str | None = None
    ollama_model: str = ""
    ollama_num_ctx: int = 4096
    tools_invoked: list[str] = field(default_factory=list)
    preference_saved_by_tool: tuple[str, str] | None = None
    allowed_research_urls: set[str] = field(default_factory=set)
    research_tool_error: bool = False
    research_fetched_plaintext: str = ""
    web_search_cache: dict[str, str] = field(default_factory=dict)
    web_presearch_done: bool = False
    web_presearch_result: str = ""
    url_prefetch_done: bool = False
    """True when Hearth fetched the user's explicit URL in code before the model ran."""
    url_prefetch_url: str = ""
    url_prefetch_body: str = ""
    web_search_sources: list[str] = field(default_factory=list)
    web_search_grounding_failed: bool = False


def build_agent(settings: Settings) -> Agent[AgentDeps, str]:
    """Create a Hearth chat agent pointed at the local Ollama OpenAI-compatible endpoint."""
    log_prompt_version_loaded()
    provider = OpenAIProvider(
        base_url=settings.ollama_base_url,
        api_key=settings.ollama_api_key,
    )
    model_settings: dict[str, Any] = {}
    if settings.ollama_reasoning_effort:
        model_settings["openai_reasoning_effort"] = settings.ollama_reasoning_effort
    model = OpenAIChatModel(
        settings.ollama_model,
        provider=provider,
        settings=model_settings or None,
    )
    agent: Agent[AgentDeps, str] = Agent(
        model,
        deps_type=AgentDeps,
        output_type=str,
        system_prompt=load_system_prompt_template(),
        capabilities=[PrepareTools(prepare_hearth_tools)],
    )

    @agent.system_prompt
    def _dynamic_working_tools(_ctx: RunContext[AgentDeps]) -> str:
        return format_working_tools_block(settings)

    @agent.system_prompt
    def _dynamic_user_context(ctx: RunContext[AgentDeps]) -> str:
        return format_user_context_block(ctx.deps.memory)

    @agent.system_prompt
    def _dynamic_prefs(ctx: RunContext[AgentDeps]) -> str:
        return f"Known preferences (durable):\n{ctx.deps.memory.format_preferences_block()}"

    @agent.system_prompt
    def _dynamic_skills(ctx: RunContext[AgentDeps]) -> str:
        return f"Enabled skills:\n{ctx.deps.skills.format_enabled_skills_block()}"

    @agent.system_prompt
    def _runtime_model(_ctx: RunContext[AgentDeps]) -> str:
        return format_runtime_block(settings)

    @agent.tool
    def save_preference(ctx: RunContext[AgentDeps], key: str, value: str) -> str:
        """Save a durable user preference that should survive restarts.

        Args:
            key: Short preference name (e.g. preferred_name, tone, timezone).
            value: The preference value to remember.
        """
        result = save_preference_tool_result(
            ctx.deps.memory,
            key=key,
            value=value,
            source="agent",
            user_turn_text=ctx.deps.user_turn_text,
        )
        if result.startswith("Saved preference"):
            ctx.deps.tools_invoked.append("save_preference")
            cleaned_key = key.strip().lower().replace(" ", "_")
            ctx.deps.preference_saved_by_tool = (cleaned_key, value.strip())
        return result

    @agent.tool
    def list_preferences(ctx: RunContext[AgentDeps]) -> str:
        """List all durable preferences currently stored for this user."""
        prefs = ctx.deps.memory.list_preferences()
        if not prefs:
            return "No preferences stored yet."
        return "\n".join(f"{p.key}: {p.value}" for p in prefs)

    @agent.tool
    def send_outbound_message(ctx: RunContext[AgentDeps], recipient: str, body: str) -> str:
        """Send an outbound message to someone. HIGH-IMPACT (outbound) — requires user yes.

        Do not call this unless the user asked you to send something. After calling,
        if approval is required, tell the user and wait for their yes/no.

        Args:
            recipient: Who to send to (name, email, or handle).
            body: Message text to send.
        """
        summary = f"Send to {recipient!r}: {body!r}"
        # Always park behind the gate — never send on the first tool call.
        prompt = ctx.deps.approvals.request(
            ctx.deps.chat_id,
            action_type="outbound_send",
            impact=ImpactTag.OUTBOUND,
            summary=summary,
            payload={"recipient": recipient, "body": body},
        )
        return (
            "APPROVAL_REQUIRED — do not claim the message was sent. "
            f"Tell the user: {prompt}"
        )

    from hearth_daemon.skills.tools import register_skill_tools
    from hearth_daemon.tools.registry import register_core_tools

    register_core_tools(agent, settings)
    register_skill_tools(agent, settings)

    logger.info(
        "Built %s agent (model=%s base_url=%s)",
        PRODUCT_NAME,
        settings.ollama_model,
        settings.ollama_base_url,
    )
    return agent


def save_preference_tool_result(
    memory: MemoryStore,
    *,
    key: str,
    value: str,
    source: str = "agent",
    user_turn_text: str | None = None,
) -> str:
    """Persist a preference or return a tool error string (never raises)."""
    cleaned_key = key.strip().lower().replace(" ", "_")
    if not cleaned_key:
        return (
            "TOOL_ERROR: preference key must not be empty. "
            "Do not claim the preference was saved."
        )
    if not (value or "").strip():
        return (
            "TOOL_ERROR: preference value must not be empty. "
            "Ask the user what to remember or skip save_preference. "
            "Do not claim the preference was saved."
        )
    if user_turn_text is not None and user_turn_text.strip():
        if not preference_value_in_user_message(value, user_turn_text):
            return (
                "TOOL_ERROR: preference value must appear in the user's message. "
                "Do not invent values. Do not claim the preference was saved."
            )
    try:
        fact = memory.set_preference(key, value, source=source)
    except ValueError as exc:
        return f"TOOL_ERROR: {exc} Do not claim the preference was saved."
    return f"Saved preference {fact.key}={fact.value}"


async def chat(
    agent: Agent[AgentDeps, str],
    *,
    deps: AgentDeps,
    user_text: str,
    message_history: list[ModelMessage] | None = None,
    disable_tools: bool = False,
    history_dropped: int = 0,
    model: Any | None = None,
    temperature: float | None = None,
) -> str:
    """Run one user turn through the agent and return the text reply."""
    # `tool_choice: 'none'` alone still advertises every tool in the OpenAI payload;
    # Ollama/llama3.2 may ignore it. `AgentDeps.tool_profile` + PrepareTools omits tools.
    history = message_history or []
    model_name = deps.ollama_model or "unknown"
    context_size = deps.ollama_num_ctx
    history_chars = model_history_char_count(history)
    log_ollama_turn_context(
        tool_profile=deps.tool_profile,
        tool_allowlist=deps.tool_allowlist,
        user_turn_text=deps.user_turn_text,
        turn_intent=deps.turn_intent,
        model_name=model_name,
        context_size=context_size,
        history=history,
        user_prompt_chars=len(user_text.strip()),
        history_chars=history_chars,
        history_dropped=history_dropped,
        agent=agent,
        memory=deps.memory,
        skills=deps.skills,
        settings=deps.settings,
        web_presearch_done=deps.web_presearch_done,
    )
    model_settings: dict[str, Any] | None = {"tool_choice": "none"} if disable_tools else None
    if temperature is not None:
        model_settings = {**(model_settings or {}), "temperature": temperature}
    run_kwargs: dict[str, Any] = {
        "deps": deps,
        "message_history": history,
        "model_settings": model_settings,
    }
    if model is not None:
        run_kwargs["model"] = model
    result = await agent.run(user_text, **run_kwargs)
    usage = result.usage
    prompt_tokens = usage.input_tokens or None
    completion_tokens = usage.output_tokens or None
    log_ollama_turn_usage(
        model_name=model_name,
        context_size=context_size,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )
    return result.output
