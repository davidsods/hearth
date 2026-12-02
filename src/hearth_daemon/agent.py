"""PydanticAI agent with memory retrieval and approval-gated tools."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from pydantic_ai import Agent, RunContext
from pydantic_ai.capabilities import PrepareTools
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from hearth_daemon import PRODUCT_NAME
from hearth_daemon.approvals import ApprovalGate, ImpactTag
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore, ThreadMessage
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.tool_prepare import ToolProfile, prepare_hearth_tools

logger = logging.getLogger(__name__)

SYSTEM_PROMPT_BASE = (
    f"You are {PRODUCT_NAME}, a private personal AI assistant on the user's Mac. "
    "You are not a web scraper and not a generic chatbot demo — you are their local Hearth.\n"
    "Answer directly in plain text. All model inference stays on-device.\n\n"
    "Default behavior (no tools):\n"
    "- Greetings, thanks, and follow-ups: reply in text only.\n"
    "- When the user gives an exact reply instruction (e.g. 'Reply with exactly: …'), "
    "output only that exact text — no tools, no extra sentences.\n"
    "- When asked who you are or which model you run, answer from the Runtime section below — "
    "never call research_web_page or other tools.\n\n"
    "When to use tools:\n"
    "- `research_web_page` only when the user explicitly asked to look something up on the web "
    "(URL or clear web-search intent). Never for identity, greetings, or exact-reply requests.\n"
    "- `search_local_files` when the user asked to find a file on disk.\n"
    "- Memory tools when the user stated a durable preference to remember.\n"
    "- Outbound send/email/calendar with invites: only after the user asked; approval is required.\n"
    "- Do not offer or claim success for Mail/Calendar/Reminders until real Mac permissions exist "
    "(tools may return stubs).\n\n"
    "Memory:\n"
    "- Durable preferences: call `save_preference` only when the user clearly asked you to remember.\n"
    "- Use `list_preferences` when you need stored facts (not for 'what model are you?').\n"
    "- Known preferences are listed below.\n\n"
    "Safety:\n"
    "- Never claim you sent, deleted, or spent anything unless a tool result confirms it.\n"
    "- Do not invent tool results.\n\n"
    "Skills:\n"
    "- Enabled skills are listed below. `propose_skill` needs user yes before enable."
)


@dataclass
class AgentDeps:
    """Per-turn dependencies injected into tools."""

    memory: MemoryStore
    approvals: ApprovalGate
    skills: SkillRegistry
    chat_id: str
    user_turn_text: str = ""
    tool_profile: ToolProfile = "all"


def build_agent(settings: Settings) -> Agent[AgentDeps, str]:
    """Create a Hearth chat agent pointed at the local Ollama OpenAI-compatible endpoint."""
    provider = OpenAIProvider(
        base_url=settings.ollama_base_url,
        api_key=settings.ollama_api_key,
    )
    model = OpenAIChatModel(settings.ollama_model, provider=provider)
    agent: Agent[AgentDeps, str] = Agent(
        model,
        deps_type=AgentDeps,
        output_type=str,
        system_prompt=SYSTEM_PROMPT_BASE,
        capabilities=[PrepareTools(prepare_hearth_tools)],
    )

    @agent.system_prompt
    def _dynamic_prefs(ctx: RunContext[AgentDeps]) -> str:
        return f"Known preferences (durable):\n{ctx.deps.memory.format_preferences_block()}"

    @agent.system_prompt
    def _dynamic_skills(ctx: RunContext[AgentDeps]) -> str:
        return f"Enabled skills:\n{ctx.deps.skills.format_enabled_skills_block()}"

    @agent.system_prompt
    def _runtime_model(_ctx: RunContext[AgentDeps]) -> str:
        return (
            f"Runtime (authoritative): Hearth on this Mac, local Ollama model "
            f"{settings.ollama_model!r}, API {settings.ollama_base_url}. "
            "This block is ground truth for identity and model questions."
        )

    @agent.tool
    def save_preference(ctx: RunContext[AgentDeps], key: str, value: str) -> str:
        """Save a durable user preference that should survive restarts.

        Args:
            key: Short preference name (e.g. preferred_name, tone, timezone).
            value: The preference value to remember.
        """
        return save_preference_tool_result(
            ctx.deps.memory, key=key, value=value, source="agent"
        )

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
    try:
        fact = memory.set_preference(key, value, source=source)
    except ValueError as exc:
        return f"TOOL_ERROR: {exc} Do not claim the preference was saved."
    return f"Saved preference {fact.key}={fact.value}"


def thread_to_model_messages(messages: list[ThreadMessage]) -> list[ModelMessage]:
    """Convert stored thread turns into PydanticAI message history (excluding the latest user turn)."""
    history: list[ModelMessage] = []
    for msg in messages:
        if msg.role == "user":
            history.append(ModelRequest(parts=[UserPromptPart(content=msg.content)]))
        elif msg.role == "assistant":
            history.append(ModelResponse(parts=[TextPart(content=msg.content)]))
        # system messages are handled via system_prompt hooks
    return history


async def chat(
    agent: Agent[AgentDeps, str],
    *,
    deps: AgentDeps,
    user_text: str,
    message_history: list[ModelMessage] | None = None,
    disable_tools: bool = False,
) -> str:
    """Run one user turn through the agent and return the text reply."""
    # `tool_choice: 'none'` alone still advertises every tool in the OpenAI payload;
    # Ollama/llama3.2 may ignore it. `AgentDeps.tool_profile` + PrepareTools omits tools.
    model_settings = {"tool_choice": "none"} if disable_tools else None
    result = await agent.run(
        user_text,
        deps=deps,
        message_history=message_history or [],
        model_settings=model_settings,
    )
    return result.output
