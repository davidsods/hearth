"""Eval-only nanobot engine (HKUDS/nanobot v0.4.2, MIT). Not used by the daemon.

Each turn builds a fresh tool registry from Hearth's turn policy, runs
``AgentRunner`` against local Ollama (or a mock provider), and lets
``verify_claimed_actions`` rewrite the reply before it is returned.
"""

from __future__ import annotations

import contextvars
import inspect
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlparse

from nanobot.agent.hook import AgentHook
from nanobot.agent.runner import AgentRunSpec, AgentRunner
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from nanobot.providers.generation import GenerationSettings
from nanobot.utils.llm_runtime import LLMRuntime

from hearth_daemon.action_verify import (
    MAX_TOOL_CALLS_PER_TURN,
    classify_tool_result,
    verify_claimed_actions,
)
from hearth_daemon.agent import SYSTEM_PROMPT_BASE
from hearth_daemon.tool_prepare import advertised_tool_names_for_profile

_PROVIDER: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "hearth_nanobot_provider", default=None
)


def push_provider(provider: Any) -> contextvars.Token[Any]:
    """Tests inject a mock provider. Eval leaves this unset."""
    return _PROVIDER.set(provider)


def reset_provider(token: contextvars.Token[Any]) -> None:
    _PROVIDER.reset(token)


class _Ctx:
    def __init__(self, deps: Any) -> None:
        self.deps = deps


class _HearthTool(Tool):
    """One Hearth tool, executed by the same function the PydanticAI agent uses."""

    def __init__(self, name: str, description: str, parameters: dict[str, Any], fn: Any, deps: Any) -> None:
        self._name = name
        self._description = description or name
        self._parameters = parameters or {"type": "object", "properties": {}}
        self._fn = fn
        self._deps = deps

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._parameters

    async def execute(self, **kwargs: Any) -> str:
        result = self._fn(_Ctx(self._deps), **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result if isinstance(result, str) else str(result)


class _RecordHook(AgentHook):
    """Record tool results, then let the verifier rewrite the final text."""

    def __init__(self, deps: Any) -> None:
        super().__init__()
        self.deps = deps

    def _remember(self, name: str, text: str, *, outcome: str = "success") -> None:
        self.deps.tool_results.append(
            classify_tool_result(name, text, outcome=outcome, source="nanobot")
        )
        if name not in self.deps.tools_invoked:
            self.deps.tools_invoked.append(name)

    async def after_execute_tool(self, context: Any, tool_call: Any, tool: Any, params: Any, result: Any) -> None:
        self._remember(str(tool_call.name), "" if result is None else str(result))

    async def on_execute_tool_error(self, context: Any, tool_call: Any, tool: Any, params: Any, error: Any) -> None:
        self._remember(str(tool_call.name), str(error), outcome="failed")

    def finalize_content(self, context: Any, content: str | None) -> str | None:
        response = getattr(context, "response", None)
        if response is not None and getattr(response, "should_execute_tools", False):
            return content
        if not content:
            return content
        return verify_claimed_actions(
            self.deps.user_turn_text or "",
            content,
            tool_results=self.deps.tool_results,
            memory=self.deps.memory,
        )


class ScriptedProvider(LLMProvider):
    """In-process model. Records the tool names offered on each request."""

    def __init__(self, replies: list[LLMResponse] | None = None) -> None:
        super().__init__(provider_name="hearth-mock")
        self._replies = list(replies or [])
        self.seen_tool_names: list[list[str]] = []

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> LLMResponse:
        self.seen_tool_names.append(_schema_names(tools))
        if self._replies:
            return self._replies.pop(0)
        return LLMResponse(content="(mock)", finish_reason="stop")

    def get_default_model(self) -> str:
        return "mock"


def install_nanobot_chat() -> None:
    """Point eval chat calls at nanobot. The daemon never calls this."""
    import sys

    import hearth_daemon.session as session

    session.chat = nanobot_chat
    runner = sys.modules.get("hearth_daemon.eval.runner")
    if runner is not None:
        runner.chat = nanobot_chat  # type: ignore[attr-defined]


def _schema_names(tools: list[dict[str, Any]] | None) -> list[str]:
    names: list[str] = []
    for tool in tools or []:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            names.append(fn["name"])
        elif isinstance(tool, dict) and isinstance(tool.get("name"), str):
            names.append(str(tool["name"]))
    return names


def _local_ollama(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        addr = ip_address(host)
    except ValueError:
        return False
    return bool(addr.is_loopback or addr.is_private)


def _offered(agent: Any, deps: Any, disable_tools: bool) -> list[str]:
    if disable_tools or getattr(deps, "tool_profile", "all") == "none":
        return []
    names = list(agent._function_toolset.tools)
    return advertised_tool_names_for_profile(
        names,
        deps.tool_profile,
        user_turn_text=getattr(deps, "user_turn_text", "") or "",
        tool_allowlist=getattr(deps, "tool_allowlist", None),
        web_presearch_done=bool(getattr(deps, "web_presearch_done", False)),
    )


def _registry(agent: Any, deps: Any, names: list[str]) -> ToolRegistry:
    registry = ToolRegistry()
    tools = agent._function_toolset.tools
    for name in names:
        tool = tools.get(name)
        if tool is None:
            continue
        schema = getattr(tool.function_schema, "json_schema", None) or {
            "type": "object",
            "properties": {},
        }
        registry.register(
            _HearthTool(name, tool.description or name, schema, tool.function, deps)
        )
    return registry


def _history(history: list[Any] | None) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for msg in history or []:
        chunks: list[str] = []
        for part in getattr(msg, "parts", ()) or ():
            content = getattr(part, "content", None)
            if isinstance(content, str) and content.strip():
                chunks.append(content)
        if not chunks:
            continue
        role = "assistant" if msg.__class__.__name__ == "ModelResponse" else "user"
        rows.append({"role": role, "content": "\n".join(chunks)})
    return rows


def _system(deps: Any, settings: Any) -> str:
    model = getattr(settings, "ollama_model", None) or getattr(deps, "ollama_model", "") or "llama3.2"
    base = getattr(settings, "ollama_base_url", None) or "http://127.0.0.1:11434/v1"
    runtime = (
        f"Runtime (authoritative): Hearth on this Mac. Local Ollama model {model!r} "
        f"(OpenAI-compatible API at {base}). "
        "Answer identity and model questions using this line only."
    )
    return "\n\n".join(
        [
            SYSTEM_PROMPT_BASE,
            f"Known preferences (durable):\n{deps.memory.format_preferences_block()}",
            f"Enabled skills:\n{deps.skills.format_enabled_skills_block()}",
            runtime,
        ]
    )


def _provider(model: Any, settings: Any, deps: Any) -> tuple[LLMProvider, str]:
    override = _PROVIDER.get()
    if override is not None:
        return override, "mock"
    if model is not None and hasattr(model, "custom_output_text") and hasattr(model, "call_tools"):
        replies: list[LLMResponse] = []
        for name in list(getattr(model, "call_tools", None) or []):
            replies.append(
                LLMResponse(
                    content=None,
                    tool_calls=[ToolCallRequest(id=f"call_{name}", name=str(name), arguments={})],
                    finish_reason="tool_calls",
                )
            )
        replies.append(
            LLMResponse(content=str(getattr(model, "custom_output_text", "") or ""), finish_reason="stop")
        )
        return ScriptedProvider(replies), "mock"
    from nanobot.providers.openai_compat_provider import OpenAICompatProvider

    base = getattr(settings, "ollama_base_url", None) or "http://127.0.0.1:11434/v1"
    if not _local_ollama(base):
        raise RuntimeError(
            f"nanobot engine refuses non-local API base {base!r}. "
            "Set HEARTH_OLLAMA_BASE_URL to Ollama on this machine."
        )
    name = (
        getattr(settings, "ollama_model", None)
        or getattr(deps, "ollama_model", None)
        or "llama3.2"
    )
    provider = OpenAICompatProvider(
        api_key=getattr(settings, "ollama_api_key", None) or "ollama",
        api_base=base,
        default_model=name,
        provider_name="ollama",
    )
    return provider, name


async def _keep_history(_messages: list[dict[str, Any]], _summary: str | None) -> str | None:
    return None


def _tokenizer_ready() -> bool:
    """Nanobot counts tokens on a background thread and uses raw bytes until it finishes."""
    from nanobot.utils import token_encoding

    token_encoding.warmup_token_encoding()
    thread = token_encoding._warmup_thread
    if thread is not None:
        thread.join(timeout=10)
    return token_encoding.get_token_encoding() is not None


async def nanobot_chat(
    agent: Any,
    *,
    deps: Any,
    user_text: str,
    message_history: list[Any] | None = None,
    disable_tools: bool = False,
    history_dropped: int = 0,
    model: Any | None = None,
    settings: Any | None = None,
    temperature: float | None = None,
) -> str:
    """Drop-in replacement for ``hearth_daemon.agent.chat``."""
    del history_dropped
    names = _offered(agent, deps, disable_tools)
    provider, model_name = _provider(model, settings, deps)
    # Default max_tokens (4096) consumes a 4096-token window and leaves no prompt budget.
    provider.generation = GenerationSettings(
        temperature=0.7 if temperature is None else float(temperature),
        max_tokens=1024,
    )
    window = int(getattr(deps, "ollama_num_ctx", None) or getattr(settings, "ollama_num_ctx", None) or 4096)
    if not _tokenizer_ready():
        window = max(window, 32768)
    runtime = LLMRuntime.capture(provider, model_name, context_window_tokens=max(window, 2048))
    messages: list[dict[str, Any]] = [{"role": "system", "content": _system(deps, settings)}]
    messages.extend(_history(message_history))
    messages.append({"role": "user", "content": user_text})
    spec = AgentRunSpec(
        initial_messages=messages,
        tools=_registry(agent, deps, names),
        runtime=runtime,
        max_iterations=MAX_TOOL_CALLS_PER_TURN + 2,
        max_tool_result_chars=12000,
        hook=_RecordHook(deps),
        consolidate_history=_keep_history,
        session_key=str(getattr(deps, "chat_id", "") or "eval"),
    )
    result = await AgentRunner().run(spec)
    return result.final_content or ""
