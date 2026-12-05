"""In-memory nanobot app: loopback Ollama, no tools, data under HEARTH_DATA_DIR/nb.

Tool turns use temperature 0.2. ``num_ctx`` is ``HEARTH_OLLAMA_NUM_CTX`` when set,
otherwise the installer's RAM tier (48 GiB -> 32768). ``keep_alive`` is the
settings value (default ``30m``). Main never sends ``max_tokens``.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from nanobot.agent.hook import AgentHook, AgentHookContext
from nanobot.agent.runner import AgentRunSpec, AgentRunner
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.config.home import set_home_path
from nanobot.config.schema import Config
from nanobot.providers.generation import GenerationSettings
from nanobot.providers.openai_compat_provider import OpenAICompatProvider
from nanobot.utils.llm_runtime import LLMRuntime

# hearth_daemon.session._TOOL_TURN_TEMPERATURE
TOOL_TURN_TEMPERATURE = 0.2
# nanobot 0.4.2 has no config keys for update checks, release feeds, WebUI, or
# pairing — those modules stay off via import guard + never starting gateway.
_FORBIDDEN_MODULE_EXACT = frozenset({"langfuse"})
_FORBIDDEN_MODULE_PREFIXES = (
    "nanobot.webui",
    "nanobot.update_",
    "nanobot.release_feed",
    "nanobot.gateway",
)
# hearth_daemon.ollama_keep_alive.DEFAULT_KEEP_ALIVE
DEFAULT_KEEP_ALIVE = "30m"
# hearth_daemon.ollama_context.RAM_NUM_CTX_TIERS — first matching tier wins.
RAM_NUM_CTX_TIERS: tuple[tuple[int, int], ...] = (
    (48, 32768),
    (24, 16384),
    (16, 8192),
    (0, 4096),
)
_KEEP_ALIVE_RE = re.compile(r"^-?\d+$|^\d+[smh]$", re.IGNORECASE)


def num_ctx_for_ram_gb(ram_gb: int) -> int:
    """Same tiers as ``hearth_daemon.ollama_context.num_ctx_for_ram_gb``."""
    for min_gb, ctx in RAM_NUM_CTX_TIERS:
        if ram_gb >= min_gb:
            return ctx
    return 4096


def detect_mac_ram_gb() -> int:
    """``sysctl hw.memsize``, as in the installer. 0 when it is not a Mac."""
    try:
        raw = subprocess.check_output(
            ["sysctl", "-n", "hw.memsize"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return int(raw) // 1024 // 1024 // 1024
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def resolve_num_ctx() -> int:
    """Match the daemon: an explicit setting wins, else the install RAM tier.

    Eval traces record ``Settings.ollama_num_ctx``. On a 48 GiB Mac the
    installer writes that setting as 32768. The field default 4096 applies
    only when neither the setting nor a known RAM tier is present.
    """
    raw = os.environ.get("HEARTH_OLLAMA_NUM_CTX")
    if raw is not None and raw.strip() != "":
        try:
            num_ctx = int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"HEARTH_OLLAMA_NUM_CTX must be an integer, got {raw!r}") from exc
        if num_ctx < 1:
            raise ValueError("HEARTH_OLLAMA_NUM_CTX must be >= 1")
        return num_ctx
    ram_env = os.environ.get("HEARTH_INSTALL_RAM_GB", "").strip()
    ram = int(ram_env) if ram_env.isdigit() else detect_mac_ram_gb()
    return num_ctx_for_ram_gb(ram)


def validate_keep_alive(value: str) -> str:
    """Same accept/normalize rules as ``hearth_daemon.ollama_keep_alive``."""
    text = (value or "").strip()
    if not text or not _KEEP_ALIVE_RE.match(text):
        raise ValueError(
            f"Invalid Ollama keep_alive {value!r}. Use -1, 0, or a duration such as 30m."
        )
    if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
        return text
    match = re.match(r"^(\d+)([smh])$", text, re.IGNORECASE)
    return f"{match.group(1)}{match.group(2).lower()}" if match else text


def require_loopback_ollama_url(url: str) -> str:
    """Refuse any base URL whose host is not loopback."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host:
        raise ValueError(f"Ollama base URL must be loopback http(s), got {url!r}")
    if host == "localhost":
        return url
    try:
        addr = ip_address(host)
    except ValueError:
        addr = None
    if addr is None or not addr.is_loopback:
        raise ValueError(f"Ollama base URL must be loopback, got {url!r}")
    return url


@dataclass(frozen=True)
class HearthSettings:
    ollama_base_url: str
    ollama_model: str
    ollama_num_ctx: int
    ollama_api_key: str
    ollama_keep_alive: str
    data_dir: Path


def load_settings() -> HearthSettings:
    raw_base_url = os.environ.get("HEARTH_OLLAMA_BASE_URL")
    if raw_base_url is None or not raw_base_url.strip():
        raise ValueError(
            "HEARTH_OLLAMA_BASE_URL must be set to a loopback Ollama /v1 URL "
            "(refusing nanobot's remote OpenAI-compatible defaults)"
        )
    return HearthSettings(
        ollama_base_url=require_loopback_ollama_url(raw_base_url),
        ollama_model=os.environ.get("HEARTH_OLLAMA_MODEL", "llama3.2") or "llama3.2",
        ollama_num_ctx=resolve_num_ctx(),
        ollama_api_key=os.environ.get("HEARTH_OLLAMA_API_KEY", "ollama") or "ollama",
        ollama_keep_alive=validate_keep_alive(
            os.environ.get("HEARTH_OLLAMA_KEEP_ALIVE", DEFAULT_KEEP_ALIVE)
        ),
        data_dir=Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser(),
    )


def merge_openai_model_settings(base: dict[str, Any] | None, *, keep_alive: str) -> dict[str, Any]:
    """Mirror ``hearth_daemon.ollama_runtime.merge_openai_model_settings``.

    That helper copies keep_alive into extra_body and leaves other keys alone.
    num_ctx is resolved separately. max_tokens is not part of the merge.
    """
    merged: dict[str, Any] = dict(base or {})
    body = dict(merged.get("extra_body") or {})
    body["keep_alive"] = keep_alive
    merged["extra_body"] = body
    return merged


@dataclass
class TurnTrace:
    tools_offered: list[str] | None = None


_turn: TurnTrace | None = None


def start_turn() -> TurnTrace:
    global _turn
    _turn = TurnTrace()
    return _turn


def update_turn(*, tools_offered: list[str] | None = None) -> None:
    if _turn is not None and tools_offered is not None:
        _turn.tools_offered = list(tools_offered)


def current_turn() -> TurnTrace | None:
    return _turn


def _offered_names(registry: ToolRegistry) -> list[str]:
    names: list[str] = []
    for schema in registry.get_definitions():
        fn = schema.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            names.append(fn["name"])
        elif isinstance(schema.get("name"), str):
            names.append(str(schema["name"]))
    return names


class _ToolsOfferedHook(AgentHook):
    """Record tools registered for the turn. The registry is empty for now."""

    def __init__(self, registry: ToolRegistry) -> None:
        super().__init__()
        self._registry = registry

    async def before_iteration(self, context: AgentHookContext) -> None:
        del context
        update_turn(tools_offered=_offered_names(self._registry))


class HearthOllamaProvider(OpenAICompatProvider):
    """Local Ollama client. Tool-turn options are forced onto the HTTP body."""

    def __init__(self, *, api_key: str, api_base: str, model: str, keep_alive: str, num_ctx: int) -> None:
        super().__init__(
            api_key=api_key,
            api_base=api_base,
            default_model=model,
            extra_body={"keep_alive": keep_alive, "options": {"num_ctx": num_ctx}},
            provider_name="ollama",
        )
        self._keep_alive = keep_alive
        self._num_ctx = num_ctx
        # Budget reserve only. Main's chat path does not send max_tokens.
        self.generation = GenerationSettings(temperature=TOOL_TURN_TEMPERATURE, max_tokens=1024)

    def _build_kwargs(self, messages, tools, model, max_tokens, temperature, reasoning_effort, tool_choice, extra_headers=None):  # type: ignore[no-untyped-def]
        del max_tokens, temperature
        kwargs = super()._build_kwargs(
            messages, tools, model, self.generation.max_tokens, TOOL_TURN_TEMPERATURE,
            reasoning_effort, tool_choice, extra_headers=extra_headers,
        )
        kwargs.pop("max_completion_tokens", None)
        kwargs.pop("max_tokens", None)
        kwargs["temperature"] = TOOL_TURN_TEMPERATURE
        extra = dict(kwargs.get("extra_body") or {})
        options = dict(extra.get("options") or {})
        options["num_ctx"] = self._num_ctx
        extra["options"] = options
        extra["keep_alive"] = self._keep_alive
        kwargs["extra_body"] = extra
        return kwargs


def assert_hearth_nb_import_guard() -> None:
    """Refuse startup when phone-home or self-update surfaces were imported."""
    import sys

    blocked = sorted(
        name
        for name in sys.modules
        if name in _FORBIDDEN_MODULE_EXACT
        or any(name.startswith(prefix) for prefix in _FORBIDDEN_MODULE_PREFIXES)
    )
    if blocked:
        raise RuntimeError(f"hearth-nb must not import blocked modules: {', '.join(blocked)}")


def bootstrap_hearth_nb(settings: HearthSettings | None = None) -> tuple[HearthSettings, Config]:
    """Load settings, build nanobot config in memory, and verify the import guard."""
    settings = settings or load_settings()
    config = build_config(settings)
    assert_hearth_nb_import_guard()
    return settings, config


def build_config(settings: HearthSettings) -> Config:
    """Build nanobot config in memory. Never reads or writes ~/.nanobot."""
    require_loopback_ollama_url(settings.ollama_base_url)
    data = settings.data_dir / "nb"
    data.mkdir(parents=True, exist_ok=True)
    set_home_path(data)
    merged = merge_openai_model_settings(
        {"temperature": TOOL_TURN_TEMPERATURE},
        keep_alive=settings.ollama_keep_alive,
    )
    extra = dict(merged["extra_body"])
    extra["options"] = {"num_ctx": settings.ollama_num_ctx}
    ollama_base = settings.ollama_base_url.strip()
    return Config.model_validate({
        "agents": {"defaults": {
            "workspace": str(data),
            "model": settings.ollama_model,
            "provider": "ollama",
            "temperature": merged["temperature"],
            "context_window_tokens": settings.ollama_num_ctx,
            "max_concurrent_subagents": 1,
            "dream": {"enabled": False},
        }},
        "channels": {
            "send_progress": False,
            "send_tool_hints": False,
            "show_reasoning": False,
        },
        "transcription": {"enabled": False},
        "providers": {"ollama": {
            "api_key": settings.ollama_api_key,
            "api_base": ollama_base,
            "extra_body": extra,
        }},
        "gateway": {"heartbeat": {"enabled": False}, "restart_mode": "exit"},
        "tools": {
            "restrict_to_workspace": True,
            "webui_allow_local_service_access": False,
            "webui_allow_remote_package_install": False,
            "web": {"enable": False},
            "exec": {"enable": False},
            "file": {"enable": False},
            "cli_apps": {"enable": False},
            "my": {"enable": False},
            "image_generation": {"enabled": False},
            "mcp_servers": {},
        },
    })


def _provider(config: Config) -> HearthOllamaProvider:
    ollama = config.providers.ollama
    if not ollama.api_base or not str(ollama.api_base).strip():
        raise ValueError(
            "Ollama api_base is required (refusing OpenAICompatProvider's https://api.openai.com/v1 default)"
        )
    extra = dict(ollama.extra_body or {})
    return HearthOllamaProvider(
        api_key=ollama.api_key or "ollama",
        api_base=str(ollama.api_base),
        model=config.agents.defaults.model,
        keep_alive=str(extra.get("keep_alive")),
        num_ctx=int(dict(extra.get("options") or {})["num_ctx"]),
    )


async def _keep_history(messages: list[dict[str, Any]], summary: str | None) -> str | None:
    del messages, summary
    return None


async def chat(user_text: str, *, settings: HearthSettings | None = None) -> str:
    """One turn, empty tool registry. Returns the assistant text."""
    settings, config = bootstrap_hearth_nb(settings)
    provider = _provider(config)
    registry = ToolRegistry()
    start_turn()
    runtime = LLMRuntime.capture(
        provider,
        config.agents.defaults.model,
        context_window_tokens=config.agents.defaults.context_window_tokens,
    )
    spec = AgentRunSpec(
        initial_messages=[{"role": "user", "content": user_text}],
        tools=registry,
        runtime=runtime,
        max_iterations=2,
        max_tool_result_chars=4000,
        hook=_ToolsOfferedHook(registry),
        consolidate_history=_keep_history,
        workspace=config.workspace_path,
        session_key="hearth-nb",
    )
    try:
        result = await AgentRunner().run(spec)
    finally:
        await provider.aclose()
    if result.final_content:
        return result.final_content
    if result.error:
        raise RuntimeError(result.error)
    return ""
