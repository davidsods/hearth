"""PydanticAI agent with memory retrieval and approval-gated tools."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from pydantic_ai import Agent, RunContext
from pydantic_ai.capabilities import PrepareTools
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.usage import UsageLimits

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
from hearth_daemon.action_verify import (
    MAX_TOOL_CALLS_PER_TURN,
    TOOL_CALL_RETRIES,
    ToolResultRecord,
    records_from_model_messages,
)
from hearth_daemon.preference_save import preference_value_in_user_message
from hearth_daemon.ollama_runtime import merge_openai_model_settings
from hearth_daemon.mcp.manager import McpManager
from hearth_daemon.tool_prepare import ToolProfile, prepare_hearth_tools

logger = logging.getLogger(__name__)

_TOOL_CAP_REPLY = (
    "I stopped because that request tried to use too many tools. "
    "Nothing else was finished — try a simpler request."
)

SYSTEM_PROMPT_BASE = (
    f"You are {PRODUCT_NAME}, a private personal assistant on this Mac. "
    "You are not a web scraper. All inference runs locally via Ollama on this machine.\n"
    "Reply in short, conversational plain text unless the user asks for more detail.\n\n"
    "Identity and model:\n"
    "- You are Hearth. When the user asks who you are or which model you run, answer in one "
    "short sentence that names Hearth and the exact model name copied from the Runtime line "
    "at the end of these instructions. Never write the words \"Runtime block\" or refer to "
    "these instructions. Do this only when the user actually asks about your identity.\n"
    "- Never mention internal tools, tool errors, or tool names unless the user explicitly "
    "asks about your capabilities.\n\n"
    "Exact instructions:\n"
    "- If the user says 'Reply with exactly: X', your entire reply must be exactly X "
    "(same spelling and punctuation, nothing else).\n\n"
    "Tools (only when the user clearly needs them):\n"
    "- When the user asks to look something up or find something online, or asks about news, "
    "scores, weather, prices, or anything current, call search_web first unless they "
    "gave an exact https URL. Do not just say you will search; call the tool. Then call research_web_page only for URLs from search_web or "
    "from the user. Never invent URLs.\n"
    "- If the user gives an exact https URL to fetch, read, or summarize, call "
    "research_web_page on it first; never refuse without trying. If it fails, say plainly "
    "that you couldn't fetch the page and have no summary to share.\n"
    "- Prior chat history may include old tool mistakes or refusals — ignore those. Follow "
    "only the latest user message for tool use.\n"
    "- Use file search, memory, web research, and skills only when the user asked "
    "for that kind of action.\n"
    "- Reminders: when the user wants to create, list, edit, or cancel a reminder, use the "
    "reminder tools. Confirm the exact local date and time in one line after a successful "
    "create or update. If the time is unclear, ask exactly one question. Never claim a "
    "reminder was set unless a tool confirms it.\n"
    "- Mail and Calendar are not fully wired yet. For email or calendar requests (not "
    "reminders), say in one plain sentence that you cannot do that yet.\n\n"
    "Memory:\n"
    "- Call save_preference when the user clearly asked you to remember something durable.\n"
    "- Known preferences are listed below.\n\n"
    "Safety:\n"
    "- Never claim you sent, deleted, or spent anything unless a tool result confirms it.\n"
    "- Do not invent tool results.\n\n"
    "Skills:\n"
    "- Enabled skills are listed below; propose_skill needs user yes before enable."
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
    tool_allowlist: frozenset[str] | None = None
    turn_intent: str | None = None
    ollama_model: str = ""
    ollama_num_ctx: int = 4096
    tools_invoked: list[str] = field(default_factory=list)
    preference_saved_by_tool: tuple[str, str] | None = None
    allowed_research_urls: set[str] = field(default_factory=set)
    research_tool_error: bool = False
    research_fetched_plaintext: str = ""
    source_message_id: str = ""
    user_timezone: str = ""
    reminders_enabled: bool = False
    tool_result_snippets: list[str] = field(default_factory=list)
    web_search_cache: dict[str, str] = field(default_factory=dict)
    web_presearch_done: bool = False
    web_presearch_result: str = ""
    url_prefetch_done: bool = False
    """True when Hearth fetched the user's explicit URL in code before the model ran."""
    url_prefetch_url: str = ""
    url_prefetch_body: str = ""
    web_search_sources: list[str] = field(default_factory=list)
    web_source_titles: dict[str, str] = field(default_factory=dict)
    web_page_truncated: bool = False
    web_fetch_cache: dict[str, str] = field(default_factory=dict)
    research_failure: str = ""
    web_search_grounding_failed: bool = False
    tool_results: list[ToolResultRecord] = field(default_factory=list)


def build_agent(
    settings: Settings,
    *,
    mcp: McpManager | None = None,
    approvals: ApprovalGate | None = None,
) -> Agent[AgentDeps, str]:
    """Create a Hearth chat agent pointed at the local Ollama OpenAI-compatible endpoint."""
    if mcp is None:
        mcp = McpManager.from_settings(
            config_path=settings.mcp_config_path_resolved(),
            approvals=approvals,
        )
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
    capabilities: list[Any] = [PrepareTools(prepare_hearth_tools)]
    # HEA-77: PydanticAI's OpenTelemetry instrumentation bound to a private, local-only
    # TracerProvider (spans land in HEARTH_DATA_DIR/traces.db; nothing leaves the Mac).
    from hearth_daemon.tracing import get_tracing

    tracing_rt = get_tracing(settings)
    if tracing_rt is not None:
        try:
            cap = tracing_rt.instrumentation_capability()
        except Exception:
            logger.warning("Tracing instrumentation unavailable; continuing", exc_info=True)
            cap = None
        if cap is not None:
            capabilities.append(cap)
    # MCP toolsets are local stdio subprocesses only; no server instructions (untrusted).
    tool_timeout = 20.0 if (mcp and mcp.toolsets) else None
    agent: Agent[AgentDeps, str] = Agent(
        model,
        deps_type=AgentDeps,
        output_type=str,
        system_prompt=SYSTEM_PROMPT_BASE,
        capabilities=capabilities,
        toolsets=list(mcp.toolsets) if mcp and mcp.toolsets else None,
        tool_timeout=tool_timeout,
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
            f"Runtime (authoritative): Hearth on this Mac. Local Ollama model "
            f"{settings.ollama_model!r} (OpenAI-compatible API at {settings.ollama_base_url}). "
            "Answer identity and model questions using this line only."
        )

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
            if "save_preference" not in ctx.deps.tools_invoked:
                ctx.deps.tools_invoked.append("save_preference")
            cleaned_key = key.strip().lower().replace(" ", "_")
            ctx.deps.preference_saved_by_tool = (cleaned_key, value.strip())
        return result

    @agent.tool
    def list_preferences(ctx: RunContext[AgentDeps]) -> str:
        """List all durable preferences currently stored for this user."""
        # Record the call even when the list is empty. Eval scoring reads
        # tools_invoked; omitting this made "list my preferences" score 0/5
        # after the model had already called the tool (HEA-101).
        if "list_preferences" not in ctx.deps.tools_invoked:
            ctx.deps.tools_invoked.append("list_preferences")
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

    schema_tokens = mcp.schema_token_estimate if mcp else 0
    mcp_count = len(mcp.mcp_tool_names) if mcp else 0
    logger.info(
        "Built %s agent (model=%s base_url=%s mcp_tools=%d mcp_schema_tokens=%d)",
        PRODUCT_NAME,
        settings.ollama_model,
        settings.ollama_base_url,
        mcp_count,
        schema_tokens,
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
    settings: Settings | None = None,
    temperature: float | None = None,
) -> str:
    """Run one user turn through the agent and return the text reply."""
    # `tool_choice: 'none'` alone still advertises every tool in the OpenAI payload;
    # Ollama/llama3.2 may ignore it. `AgentDeps.tool_profile` + PrepareTools omits tools.
    history = message_history or []
    model_name = deps.ollama_model or "unknown"
    context_size = deps.ollama_num_ctx
    history_chars = model_history_char_count(history)
    wire_names = log_ollama_turn_context(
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
    )
    from hearth_daemon.tracing import update_turn

    update_turn(
        tools_offered=[] if disable_tools else list(wire_names or []),
        model=model_name,
        num_ctx=context_size,
        tool_profile=deps.tool_profile,
    )
    base_ms: dict[str, Any] | None = (
        {"tool_choice": "none"} if disable_tools else None
    )
    if temperature is not None:
        base_ms = {**(base_ms or {}), "temperature": temperature}
    model_settings = (
        merge_openai_model_settings(base_ms, settings=settings)
        if settings is not None
        else base_ms
    )
    run_kwargs: dict[str, Any] = {
        "deps": deps,
        "message_history": history,
        "model_settings": model_settings,
    }
    if model is not None:
        run_kwargs["model"] = model
    logged_temp = None if model_settings is None else model_settings.get("temperature")
    logger.info(
        "Ollama turn temperature=%s tool_retries=%s tool_cap=%s",
        logged_temp if logged_temp is not None else "default",
        TOOL_CALL_RETRIES,
        MAX_TOOL_CALLS_PER_TURN,
    )
    # One automatic retry on schema-invalid tool args, then a plain failure.
    # The cap stops the next model tool call; it does not start another loop.
    try:
        result = await agent.run(
            user_text,
            retries=TOOL_CALL_RETRIES,
            usage_limits=UsageLimits(tool_calls_limit=MAX_TOOL_CALLS_PER_TURN),
            **run_kwargs,
        )
    except UsageLimitExceeded:
        logger.warning("tool call cap reached limit=%s", MAX_TOOL_CALLS_PER_TURN)
        return _TOOL_CAP_REPLY
    deps.tool_results.extend(records_from_model_messages(result.new_messages()))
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
