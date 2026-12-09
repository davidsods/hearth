"""In-memory nanobot app: loopback Ollama, Hearth tools on the provider request.

Tool turns use temperature 0.2. ``num_ctx`` is ``HEARTH_OLLAMA_NUM_CTX`` when set,
otherwise the installer's RAM tier (48 GiB -> 32768). ``keep_alive`` is the
settings value (default ``30m``). ``HEARTH_OLLAMA_PRELOAD_ON_STARTUP`` triggers
``warmup_ollama``. Default model follows RAM tier (24 GiB+ -> ``gpt-oss:20b``)
with ``HEARTH_OLLAMA_REASONING_EFFORT`` defaulting to ``low`` for gpt-oss. Main
never sends ``max_tokens``.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from ipaddress import ip_address
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from nanobot.agent.hook import CompositeHook
from nanobot.agent.runner import AgentRunSpec, AgentRunner
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.config.home import set_home_path
from nanobot.config.schema import Config
from nanobot.providers.generation import GenerationSettings
from nanobot.providers.openai_compat_provider import OpenAICompatProvider
from nanobot.utils.llm_runtime import LLMRuntime

from hearth_nb.context_budget import effective_turn_budget_tokens, estimated_tokens_to_chars
from hearth_nb.documents.limits import (
    DOCUMENT_EXTRACT_TIMEOUT_SEC_DEFAULT,
    DOCUMENT_MAX_BYTES_DEFAULT,
    DOCUMENT_MAX_PAGES_DEFAULT,
    DOCUMENT_MAX_STORED_CHARS_DEFAULT,
)
from hearth_nb.ollama_defaults import (
    default_reasoning_effort_for_model,
    detect_physical_ram_gib,
    ollama_base_model_from_env,
    ollama_model_from_env,
    ollama_reasoning_effort_from_env,
    resolve_default_base_ollama_model,
)
from hearth_nb.approvals import ApprovalGate
from hearth_nb.intent_router import TurnIntent, resolve_turn_route
from hearth_nb.turn_policy import TurnRoute
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.integrity_hook import HearthIntegrityHook, TurnIntegrityState
from hearth_nb.documents.sheets_flag import sheets_enabled_from_env
from hearth_nb.preference_turn import (
    apply_preference_turn_before_agent,
    reset_preference_turn_memory,
)
from hearth_nb.skill_turn import (
    apply_skill_turn_before_agent,
    augment_turn_route_for_enabled_skill,
)
from hearth_nb.ollama_keep_alive import DEFAULT_KEEP_ALIVE, validate_keep_alive
from hearth_nb.ollama_runtime import PreloadResult, merge_openai_model_settings, preload_ollama_model
from hearth_nb.briefing.runtime import (
    BriefingTurnContext,
    nb_briefing_enabled,
    set_briefing_turn_context,
)
from hearth_nb.reminders.runtime import (
    ReminderTurnContext,
    nb_reminders_enabled,
    set_reminder_turn_context,
)
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.prompts.loader import (
    compose_hearth_system_prompt,
    estimate_turn_prompt_tokens,
    log_turn_system_prompt,
)
from hearth_nb.mcp.client import mcp_enabled_from_env, resolve_mcp_config_path
from hearth_nb.tools.registry import build_routed_tool_registry, offered_tool_names
from hearth_nb import tracing as trace_db
from hearth_nb.tracing_hook import TracingHook
from hearth_nb.thread_history import ThreadHistory, replay_text_messages, thread_history_enabled
from hearth_nb.turn_trace import TurnTrace, current_turn, start_turn, update_turn
from hearth_nb.why_command import record_why_for_completed_turn
from hearth_nb.capabilities_help import capabilities_help_turn_reply
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.mail.flags import nb_mail_draft_enabled
from hearth_nb.secret_redaction import redact_secrets

# hearth_daemon.session._TOOL_TURN_TEMPERATURE
TOOL_TURN_TEMPERATURE = 0.2
# Nanobot context governance only: old engine never sent max_tokens (PR #126 / hearth_daemon).
HEARTH_NB_CONTEXT_MAX_OUTPUT_RESERVE = 0
# nanobot 0.4.2 has no config keys for update checks, release feeds, WebUI, or
# pairing — those modules stay off via import guard + never starting gateway.
_FORBIDDEN_MODULE_EXACT = frozenset({"langfuse"})
_FORBIDDEN_MODULE_PREFIXES = (
    "nanobot.webui",
    "nanobot.update_",
    "nanobot.release_feed",
    "nanobot.gateway",
)

# hearth_daemon.ollama_context.RAM_NUM_CTX_TIERS — first matching tier wins.
RAM_NUM_CTX_TIERS: tuple[tuple[int, int], ...] = (
    (48, 32768),
    (24, 16384),
    (16, 8192),
    (0, 4096),
)


def num_ctx_for_ram_gb(ram_gb: int) -> int:
    """Same tiers as ``hearth_daemon.ollama_context.num_ctx_for_ram_gb``."""
    for min_gb, ctx in RAM_NUM_CTX_TIERS:
        if ram_gb >= min_gb:
            return ctx
    return 4096


def detect_mac_ram_gb() -> int:
    """``sysctl hw.memsize``, as in the installer. 0 when it is not a Mac."""
    return detect_physical_ram_gib()


def _parse_tracing_enabled() -> bool:
    raw = os.environ.get("HEARTH_TRACING")
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def _parse_tracing_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return int(str(raw).strip())


def _parse_tracing_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return float(str(raw).strip())


def _parse_preload_on_startup() -> bool:
    raw = os.environ.get("HEARTH_OLLAMA_PRELOAD_ON_STARTUP")
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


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


def require_loopback_ollama_url(url: str) -> str:
    """Refuse any base URL whose host is not loopback."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host:
        raise ValueError(
            "Ollama base URL must be loopback http(s) (127.0.0.1, ::1, or localhost)."
        )
    if host == "localhost":
        return url
    try:
        addr = ip_address(host)
    except ValueError:
        addr = None
    if addr is None or not addr.is_loopback:
        raise ValueError(
            "Ollama base URL must be loopback (127.0.0.1, ::1, or localhost)."
        )
    return url


@dataclass(frozen=True)
class HearthSettings:
    ollama_base_url: str
    ollama_model: str
    ollama_num_ctx: int
    ollama_api_key: str
    ollama_keep_alive: str
    ollama_preload_on_startup: bool
    ollama_reasoning_effort: str | None
    data_dir: Path
    intent_router_mode: str = "hybrid"
    tracing_enabled: bool = True
    tracing_max_turns: int = trace_db.DEFAULT_MAX_TURNS
    tracing_max_mb: float = float(trace_db.DEFAULT_MAX_MB)
    telegram_allowed_chat_ids: tuple[int, ...] = ()
    telegram_allow_unrestricted: bool = False
    document_max_bytes: int = DOCUMENT_MAX_BYTES_DEFAULT
    nb_reminders_enabled: bool = False
    document_max_pages: int = DOCUMENT_MAX_PAGES_DEFAULT
    document_max_stored_chars: int = DOCUMENT_MAX_STORED_CHARS_DEFAULT
    document_extract_timeout_sec: float = DOCUMENT_EXTRACT_TIMEOUT_SEC_DEFAULT
    document_qa_enabled: bool = False
    nb_doc_followup_enabled: bool = False
    nb_research_enabled: bool = False
    sheets_enabled: bool = False
    mcp_enabled: bool = False
    mcp_config_path: Path | None = None
    thread_history_enabled: bool = False


def load_settings() -> HearthSettings:
    raw_base_url = os.environ.get("HEARTH_OLLAMA_BASE_URL")
    if raw_base_url is None or not raw_base_url.strip():
        raise ValueError(
            "HEARTH_OLLAMA_BASE_URL must be set to a loopback Ollama /v1 URL "
            "(refusing nanobot's remote OpenAI-compatible defaults)"
        )
    ram_env = os.environ.get("HEARTH_INSTALL_RAM_GB", "").strip()
    ram_gb = int(ram_env) if ram_env.isdigit() else detect_physical_ram_gib()
    ollama_model = resolve_default_base_ollama_model(
        ram_gb=ram_gb,
        explicit_model=ollama_model_from_env(),
        explicit_base_model=ollama_base_model_from_env(),
    )
    reasoning_effort = default_reasoning_effort_for_model(
        ollama_model,
        explicit_effort=ollama_reasoning_effort_from_env(),
    )
    return HearthSettings(
        ollama_base_url=require_loopback_ollama_url(raw_base_url),
        ollama_model=ollama_model,
        ollama_num_ctx=resolve_num_ctx(),
        ollama_api_key=os.environ.get("HEARTH_OLLAMA_API_KEY", "ollama") or "ollama",
        ollama_keep_alive=validate_keep_alive(
            os.environ.get("HEARTH_OLLAMA_KEEP_ALIVE", DEFAULT_KEEP_ALIVE)
        ),
        ollama_preload_on_startup=_parse_preload_on_startup(),
        ollama_reasoning_effort=reasoning_effort,
        intent_router_mode=(
            os.environ.get("HEARTH_INTENT_ROUTER", "hybrid") or "hybrid"
        ).lower(),
        data_dir=Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser(),
        tracing_enabled=_parse_tracing_enabled(),
        tracing_max_turns=_parse_tracing_int(
            "HEARTH_TRACING_MAX_TURNS", trace_db.DEFAULT_MAX_TURNS
        ),
        tracing_max_mb=_parse_tracing_float(
            "HEARTH_TRACING_MAX_MB", float(trace_db.DEFAULT_MAX_MB)
        ),
        telegram_allowed_chat_ids=_parse_allowed_chat_ids(),
        telegram_allow_unrestricted=_parse_allow_unrestricted(),
        document_max_bytes=_parse_document_max_bytes(),
        document_max_pages=_parse_document_max_pages(),
        document_max_stored_chars=_parse_document_max_stored_chars(),
        document_extract_timeout_sec=_parse_document_extract_timeout_sec(),
        document_qa_enabled=_parse_document_qa_enabled(),
        nb_doc_followup_enabled=_parse_nb_doc_followup_enabled(),
        nb_research_enabled=_parse_nb_research_enabled(),
        sheets_enabled=sheets_enabled_from_env(),
        nb_reminders_enabled=nb_reminders_enabled(),
        mcp_enabled=mcp_enabled_from_env(),
        mcp_config_path=resolve_mcp_config_path(),
        thread_history_enabled=thread_history_enabled(),
    )


def _parse_document_max_bytes() -> int:
    raw = os.environ.get("HEARTH_DOCUMENT_MAX_BYTES")
    if raw is None or not str(raw).strip():
        return DOCUMENT_MAX_BYTES_DEFAULT
    value = int(str(raw).strip())
    if value < 1:
        raise ValueError("HEARTH_DOCUMENT_MAX_BYTES must be >= 1")
    return value


def _parse_document_max_pages() -> int:
    raw = os.environ.get("HEARTH_DOCUMENT_MAX_PAGES")
    if raw is None or not str(raw).strip():
        return DOCUMENT_MAX_PAGES_DEFAULT
    value = int(str(raw).strip())
    if value < 1:
        raise ValueError("HEARTH_DOCUMENT_MAX_PAGES must be >= 1")
    return value


def _parse_document_max_stored_chars() -> int:
    raw = os.environ.get("HEARTH_DOCUMENT_MAX_STORED_CHARS")
    if raw is None or not str(raw).strip():
        return DOCUMENT_MAX_STORED_CHARS_DEFAULT
    value = int(str(raw).strip())
    if value < 1:
        raise ValueError("HEARTH_DOCUMENT_MAX_STORED_CHARS must be >= 1")
    return value


def _parse_document_extract_timeout_sec() -> float:
    raw = os.environ.get("HEARTH_DOCUMENT_EXTRACT_TIMEOUT_SEC")
    if raw is None or not str(raw).strip():
        return DOCUMENT_EXTRACT_TIMEOUT_SEC_DEFAULT
    value = float(str(raw).strip())
    if value <= 0:
        raise ValueError("HEARTH_DOCUMENT_EXTRACT_TIMEOUT_SEC must be > 0")
    return value


def _parse_document_qa_enabled() -> bool:
    raw = os.environ.get("HEARTH_NB_DOCUMENT_QA_ENABLED")
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _parse_nb_doc_followup_enabled() -> bool:
    raw = os.environ.get("HEARTH_NB_DOC_FOLLOWUP_ENABLED")
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _parse_nb_research_enabled() -> bool:
    from hearth_nb.research_turn import nb_research_enabled

    return nb_research_enabled()


def _parse_allowed_chat_ids() -> tuple[int, ...]:
    """Same comma-separated integers as ``hearth_daemon.config.Settings``."""
    raw = os.environ.get("HEARTH_TELEGRAM_ALLOWED_CHAT_IDS")
    if raw is None or not str(raw).strip():
        return ()
    parts = [part.strip() for part in str(raw).split(",") if part.strip()]
    try:
        return tuple(int(part) for part in parts)
    except ValueError as exc:
        raise ValueError(
            "HEARTH_TELEGRAM_ALLOWED_CHAT_IDS must be comma-separated integers, "
            f"got {raw!r}"
        ) from exc


def _parse_allow_unrestricted() -> bool:
    """Pydantic-settings bool for ``HEARTH_TELEGRAM_ALLOW_UNRESTRICTED`` (default false)."""
    raw = os.environ.get("HEARTH_TELEGRAM_ALLOW_UNRESTRICTED")
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


async def warmup_ollama(settings: HearthSettings | None = None) -> PreloadResult:
    """Warm-load ``HEARTH_OLLAMA_MODEL`` when ``HEARTH_OLLAMA_PRELOAD_ON_STARTUP`` is true."""
    settings = settings or load_settings()
    return await preload_ollama_model(settings)


class HearthOllamaProvider(OpenAICompatProvider):
    """Local Ollama client. Tool-turn options are forced onto the HTTP body."""

    def __init__(
        self,
        *,
        api_key: str,
        api_base: str,
        model: str,
        keep_alive: str,
        num_ctx: int,
        reasoning_effort: str | None = None,
    ) -> None:
        super().__init__(
            api_key=api_key,
            api_base=api_base,
            default_model=model,
            extra_body={"keep_alive": keep_alive, "options": {"num_ctx": num_ctx}},
            provider_name="ollama",
        )
        self._keep_alive = keep_alive
        self._num_ctx = num_ctx
        self._reasoning_effort = reasoning_effort
        self.generation = GenerationSettings(
            temperature=TOOL_TURN_TEMPERATURE,
            max_tokens=HEARTH_NB_CONTEXT_MAX_OUTPUT_RESERVE,
        )

    def estimate_prompt_tokens(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
    ) -> tuple[int, str]:
        del model
        return estimate_turn_prompt_tokens(messages, tools), "hearth_nb_chars_per_4"

    def _build_kwargs(self, messages, tools, model, max_tokens, temperature, reasoning_effort, tool_choice, extra_headers=None):  # type: ignore[no-untyped-def]
        del max_tokens, temperature
        effort = reasoning_effort if reasoning_effort is not None else self._reasoning_effort
        kwargs = super()._build_kwargs(
            messages, tools, model, self.generation.max_tokens, TOOL_TURN_TEMPERATURE,
            effort, tool_choice, extra_headers=extra_headers,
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
        from hearth_nb.provider_request_log import maybe_dump_provider_request

        maybe_dump_provider_request(kwargs)
        return kwargs


def _forbidden_modules_loaded_since(before: frozenset[str]) -> list[str]:
    import sys

    return sorted(
        name
        for name in sys.modules
        if name not in before
        and (
            name in _FORBIDDEN_MODULE_EXACT
            or any(name.startswith(prefix) for prefix in _FORBIDDEN_MODULE_PREFIXES)
        )
    )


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
    import sys

    modules_before = frozenset(sys.modules)
    settings = settings or load_settings()
    config = build_config(settings)
    blocked = _forbidden_modules_loaded_since(modules_before)
    if blocked:
        raise RuntimeError(f"hearth-nb must not import blocked modules: {', '.join(blocked)}")
    return settings, config


def build_config(settings: HearthSettings) -> Config:
    """Build nanobot config in memory. Never reads or writes ~/.nanobot."""
    require_loopback_ollama_url(settings.ollama_base_url)
    data = settings.data_dir / "nb"
    data.mkdir(parents=True, exist_ok=True)
    set_home_path(data)
    merged = merge_openai_model_settings(
        {"temperature": TOOL_TURN_TEMPERATURE},
        settings=settings,
    ) or {"temperature": TOOL_TURN_TEMPERATURE, "extra_body": {}}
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


def _provider(config: Config, settings: HearthSettings) -> HearthOllamaProvider:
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
        reasoning_effort=settings.ollama_reasoning_effort,
    )


async def _keep_history(messages: list[dict[str, Any]], summary: str | None) -> str | None:
    del messages, summary
    return None


def _tool_output_text(state: TurnIntegrityState) -> list[str]:
    """Tool bodies from this turn. Stored untrusted; not replayed as assistant text."""
    return [rec.content for rec in state.tool_results if (rec.content or "").strip()]


def _send_privacy_redaction_for_turn(
    state: TurnIntegrityState,
    tracing_hook: TracingHook,
) -> bool:
    from hearth_nb.send.privacy import send_privacy_redaction_needed

    if tracing_hook.misrouted_outbound_send_redact:
        return True
    if send_privacy_redaction_needed(
        tools_invoked=tracing_hook.tools_invoked,
        send_approval_in_turn=tracing_hook.send_approval_in_turn,
    ):
        return True
    return any(rec.name == "send_outbound_message" for rec in state.tool_results)


def _remember_turn(
    history: ThreadHistory | None,
    user_text: str,
    reply: str,
    *,
    state: TurnIntegrityState | None = None,
    doc_view: object | None = None,
    file_context: str | None = None,
    carry_untrusted: bool = False,
    redact_send_history: bool = False,
) -> None:
    """Store one completed turn. Document, file, and tainted-replay text are untrusted."""
    if history is None or not (reply or "").strip():
        return
    from hearth_nb.send.privacy import outbound_send_user_storage_redaction_enabled

    if not redact_send_history and outbound_send_user_storage_redaction_enabled(user_text):
        redact_send_history = True
    if redact_send_history:
        from hearth_nb.send.privacy import (
            redact_send_trace_final_reply,
            redact_send_trace_user_message,
        )

        reply = redact_send_trace_final_reply(reply, is_send_turn=True)
        user_text = redact_send_trace_user_message(user_text, is_send_turn=True)
        sources: list[str] = []
    else:
        sources = _tool_output_text(state) if state is not None else []
    excerpt = getattr(doc_view, "excerpt", None) if doc_view is not None else None
    if isinstance(excerpt, str) and excerpt.strip():
        sources.append(excerpt)
    elif file_context and file_context.strip():
        from hearth_nb.photos.prompt import (
            collapse_image_text_for_history,
            is_rendered_image_text_message,
        )

        if is_rendered_image_text_message(file_context):
            sources.append(collapse_image_text_for_history(file_context))
        else:
            sources.append(file_context)
    history.append(
        user_text,
        reply,
        tool_outputs=sources,
        untrusted=(
            doc_view is not None
            or bool(file_context and file_context.strip())
            or carry_untrusted
        ),
    )


def _log_redacted_send_approval_turn(
    settings: HearthSettings,
    *,
    chat_id: str,
    trace_channel: str,
    user_text: str,
    reply: str,
) -> None:
    from hearth_nb import tracing as trace_db_mod
    from hearth_nb.send.privacy import (
        mark_send_trace_user_message_redacted,
        redact_send_trace_final_reply,
        redact_send_trace_user_message,
    )

    stored_user = redact_send_trace_user_message(user_text, is_send_turn=True)
    with trace_db_mod.turn_trace(
        settings,
        source="hearth-nb",
        channel=trace_channel,
        chat_id=chat_id,
        user_message=stored_user,
    ) as traced:
        if traced.enabled:
            mark_send_trace_user_message_redacted(traced)
            traced.final_reply = redact_send_trace_final_reply(reply, is_send_turn=True)


def remember_channel_turn(settings: HearthSettings, chat_id: str, user_text: str, reply: str) -> None:
    """Store a completed turn that never entered ``chat`` (approval, help)."""
    if not settings.thread_history_enabled or not (reply or "").strip():
        return
    ThreadHistory(settings.data_dir / "nb", str(chat_id), settings.ollama_num_ctx).append(
        user_text, reply
    )


async def chat(
    user_text: str,
    *,
    settings: HearthSettings | None = None,
    system_prompt: str | None = None,
    registry: ToolRegistry | None = None,
    tool_pool: Iterable[Tool] | None = None,
    approval_gate: ApprovalGate | None = None,
    chat_id: str = "hearth-nb",
    prior_messages: list[tuple[str, str]] | None = None,
    integrity_state: TurnIntegrityState | None = None,
    channel_deliveries: list[str] | None = None,
    trace_channel: str = "hearth-nb",
    model_user_text: str | None = None,
    inbound_document_view: object | None = None,
    uploaded_file_context: str | None = None,
    turn_route: TurnRoute | None = None,
    source_message_id: str | None = None,
    reply_target_text: str | None = None,
    user_id: str | None = None,
) -> str:
    """One turn. Returns assistant text after sanitize + action_verify."""
    settings, config = bootstrap_hearth_nb(settings)
    from hearth_nb.approvals import bind_approval_user_id, current_approval_user_id
    from hearth_nb.skills import loader as skill_loader

    bind_approval_user_id(str(user_id if user_id is not None else chat_id))

    if approval_gate is None and skill_loader.skills_enabled_from_env():
        from hearth_nb.channels.telegram_approvals import approval_gate_for

        approval_gate = approval_gate_for(settings)
    history = (
        ThreadHistory(config.workspace_path, chat_id, settings.ollama_num_ctx)
        if settings.thread_history_enabled else None
    )
    if approval_gate is not None and approval_gate.has_pending(chat_id):
        from hearth_nb.approvals import current_approval_user_id

        pending_before = approval_gate.get_pending(chat_id)
        send_approval_turn = (
            pending_before is not None
            and pending_before.action_type == "send_outbound_message"
        )
        approval_user = str(user_id or current_approval_user_id(chat_id))
        if send_approval_turn:
            from hearth_nb.send_turn import redraft_pending_send_from_edit

            edit_reply = await redraft_pending_send_from_edit(
                user_text,
                pending=pending_before,
                approval_gate=approval_gate,
                chat_id=chat_id,
                acting_user_id=approval_user,
            )
            if edit_reply is not None:
                if send_approval_turn:
                    _log_redacted_send_approval_turn(
                        settings,
                        chat_id=chat_id,
                        trace_channel=trace_channel,
                        user_text=user_text,
                        reply=edit_reply,
                    )
                _remember_turn(
                    history,
                    user_text,
                    edit_reply,
                    redact_send_history=send_approval_turn,
                )
                return edit_reply
        pending_reply = approval_gate.handle_user_reply(
            chat_id, user_text, user_id=approval_user
        )
        if pending_reply is not None:
            if send_approval_turn:
                _log_redacted_send_approval_turn(
                    settings,
                    chat_id=chat_id,
                    trace_channel=trace_channel,
                    user_text=user_text,
                    reply=pending_reply,
                )
            _remember_turn(
                history,
                user_text,
                pending_reply,
                redact_send_history=send_approval_turn,
            )
            return pending_reply
    from hearth_nb import important_dates

    if (
        important_dates.enabled()
        and model_user_text is None
        and inbound_document_view is None
        and uploaded_file_context is None
    ):
        dates_reply = await important_dates.reply(user_text, settings.data_dir, chat_id)
        if dates_reply is not None:
            dates_reply = redact_secrets(dates_reply)
            _remember_turn(history, user_text, dates_reply)
            return dates_reply

    from hearth_nb.flags import goals_enabled

    if goals_enabled() and model_user_text is None and not (inbound_document_view or uploaded_file_context):
        from hearth_nb.goals import goal_reply
        from hearth_nb.reply_sanitize import sanitize_assistant_reply

        reply = goal_reply(
            settings.data_dir, chat_id, user_text, source_message_id, reply_target_text,
            can_schedule=trace_channel == "telegram",
        )
        if reply is not None:
            reply = sanitize_assistant_reply(reply)
            _remember_turn(history, user_text, reply)
            return reply
    from hearth_nb.tools.apple_notes import apple_notes_request

    if model_user_text is None and inbound_document_view is None and not uploaded_file_context:
        if notes_request := apple_notes_request(user_text):
            tool, arguments, command = notes_request
            # Trace the command without retaining note contents, IDs, or queries.
            with trace_db.turn_trace(
                settings, source="hearth-nb", channel=trace_channel, chat_id=chat_id,
                user_message=command,
            ) as traced:
                result = await tool.execute(**arguments)
                traced.tools_invoked = [tool.name]
                if result.is_error:
                    traced.status = "error"
            return finalize_turn_reply(user_text, result, tool_results=())
    from hearth_nb.meal_planning import meal_request, run_meal_turn

    meal = meal_request(user_text)
    if meal is not None and not meal.urls:
        turn_route = TurnRoute(tool_profile="none")
    else:
        # A recipe link on its own line routes like the same request on one line.
        route_text = re.sub(r"\s*\n\s*", ": ", user_text.strip(), count=1) if meal is not None else user_text
        turn_route = turn_route or await resolve_turn_route(
            route_text, settings, reply_target_text=reply_target_text
        )
    from hearth_nb.documents.prompt import (
        DocumentView,
        prepare_uploaded_file_context_message,
        user_message_needs_uploaded_file_context,
        user_messages_for_document_view,
    )
    from hearth_nb.document_memory import document_memory_store
    from hearth_nb.document_turn import document_view_for_chat_turn

    doc_view: DocumentView | None = None
    file_turn = None
    if model_user_text is None and inbound_document_view is None:
        from hearth_nb.file_read_turn import try_file_read_turn

        file_turn = await try_file_read_turn(user_text, settings=settings, chat_id=chat_id)
        if file_turn is not None:
            inbound_document_view = file_turn.view
    if inbound_document_view is not None:
        doc_view = inbound_document_view  # type: ignore[assignment]
    elif model_user_text is None and file_turn is None:
        doc_view, turn_route = document_view_for_chat_turn(
            user_text,
            settings=settings,
            chat_id=chat_id,
            turn_route=turn_route,
        )
    memory_store = document_memory_store(settings.data_dir)
    file_context = uploaded_file_context
    if file_context is None and doc_view is None and settings.document_qa_enabled:
        if user_message_needs_uploaded_file_context(user_text):
            file_context = prepare_uploaded_file_context_message(
                memory_store,
                chat_id,
                user_text,
                num_ctx=settings.ollama_num_ctx,
            )
    if file_context is None and doc_view is None:
        from hearth_nb.photos.followup import prepare_photo_context_message

        file_context = prepare_photo_context_message(memory_store, chat_id, user_text)
    from hearth_nb.documents.pipeline import (
        document_text_tool_route,
        document_turn_route,
        spreadsheet_document_tool_route,
    )

    if doc_view is not None:
        sheet_route = spreadsheet_document_tool_route(
            settings, chat_id, user_text, turn_route
        )
        turn_route = (
            sheet_route if sheet_route is not None else document_turn_route(turn_route, user_text)
        )
    elif file_context:
        turn_route = document_text_tool_route(turn_route, user_text)
    if skill_loader.skills_enabled_from_env():
        skill_rt = skill_loader.skill_runtime_for_data_dir(settings.data_dir)
        turn_route = augment_turn_route_for_enabled_skill(
            user_text, turn_route, skill_rt.registry
        )
    from hearth_nb.documents.prompt import untrusted_document_text_for_preference_save

    untrusted_document_text = untrusted_document_text_for_preference_save(
        user_text=user_text,
        doc_view=doc_view,  # type: ignore[arg-type]
        file_context=file_context,
        memory=memory_store,
        chat_id=chat_id,
        num_ctx=settings.ollama_num_ctx,
    )
    provider = _provider(config, settings)
    from hearth_nb.reminders.runtime import reset_reminder_turn_source_anchor, resolve_reminder_source_message_id

    reset_reminder_turn_source_anchor()
    turn_source_id = (
        resolve_reminder_source_message_id(source_message_id)
        if nb_reminders_enabled()
        else source_message_id
    )
    set_reminder_turn_context(
        ReminderTurnContext(
            chat_id=chat_id,
            user_turn_text=user_text,
            untrusted_document_text=untrusted_document_text,
            source_message_id=turn_source_id,
        )
    )
    if (os.environ.get("HEARTH_NB_BROWSER_ENABLED") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        from hearth_nb.browser.runtime import begin_browser_turn

        begin_browser_turn(user_text)
    from hearth_nb.undo_turn import try_undo_turn_reply

    undo_reply = try_undo_turn_reply(
        user_text, chat_id=chat_id, source_message_id=source_message_id
    )
    if undo_reply is not None:
        from hearth_nb.document_memory import hearth_db_store as _hearth_db_for_undo
        from hearth_nb.finalize_reply import finalize_turn_reply as _finalize_undo_reply

        finalized = _finalize_undo_reply(
            user_text,
            undo_reply,
            tool_results=[],
            memory=_hearth_db_for_undo(settings.data_dir),
        )
        set_reminder_turn_context(None)
        _remember_turn(history, user_text, finalized)
        return finalized
    if nb_briefing_enabled():
        set_briefing_turn_context(
            BriefingTurnContext(chat_id=chat_id, user_turn_text=user_text)
        )
    if registry is None:
        pool = list(tool_pool if tool_pool is not None else build_hearth_tool_pool(settings))
        if approval_gate is None and (pool or skill_loader.skills_enabled_from_env()):
            from hearth_nb.channels.telegram_approvals import approval_gate_for

            approval_gate = approval_gate_for(settings)
        if skill_loader.skills_enabled_from_env():
            if approval_gate is None:
                raise ValueError("HEARTH_NB_SKILLS_ENABLED requires approval_gate for skill tools")
            skill_loader.register_skill_enable_executor(approval_gate, settings.data_dir)
            rt = skill_loader.skill_runtime_for_data_dir(settings.data_dir)
            pool.extend(skill_loader.build_wrapped_skill_tools(rt.registry, gate=approval_gate, chat_id=chat_id))
        if pool:
            if approval_gate is None:
                from hearth_nb.channels.telegram_approvals import approval_gate_for

                approval_gate = approval_gate_for(settings)
            registry = build_routed_tool_registry(
                pool,
                user_text=user_text,
                route=turn_route,
                gate=approval_gate,
                chat_id=chat_id,
            )
        else:
            registry = ToolRegistry()
    start_turn()
    intent = turn_route.turn_intent
    update_turn(
        tool_profile=turn_route.tool_profile,
        turn_intent=intent.value if intent is not None else None,
    )
    state = integrity_state or TurnIntegrityState(user_text=user_text)
    if integrity_state is not None and not integrity_state.user_text:
        state.user_text = user_text
    intent_label = intent.value if intent is not None else ""
    from hearth_nb.send.privacy import (
        SEND_TRACE_USER_MESSAGE,
        mark_send_trace_user_message_redacted,
        redact_send_trace_final_reply,
        send_privacy_redaction_needed,
        trace_user_message_for_privacy,
    )

    trace_user_line = trace_user_message_for_privacy(user_text)
    with trace_db.turn_trace(
        settings,
        source="hearth-nb",
        channel=trace_channel,
        chat_id=chat_id,
        user_message=trace_user_line,
    ) as traced:
        if traced.enabled and trace_user_line == SEND_TRACE_USER_MESSAGE:
            mark_send_trace_user_message_redacted(traced)
        if file_turn is not None and file_turn.reply is not None:  # HEA-52: no model
            await provider.aclose()
            set_reminder_turn_context(None)
            if nb_briefing_enabled():
                set_briefing_turn_context(None)
            if traced.enabled:
                traced.final_reply = file_turn.reply
            _remember_turn(history, user_text, file_turn.reply)
            return file_turn.reply

        # HEA-246: answer help turns without the model, so it cannot name itself.
        if model_user_text is None and doc_view is None and not file_context:
            help_reply = capabilities_help_turn_reply(user_text)
            if help_reply is not None:
                await provider.aclose()
                set_reminder_turn_context(None)
                if nb_briefing_enabled():
                    set_briefing_turn_context(None)
                if traced.enabled:
                    traced.final_reply = help_reply
                return help_reply
            from hearth_nb.watch.turn import try_watch_turn_reply

            watch_reply = await try_watch_turn_reply(user_text, settings=settings, chat_id=chat_id)
            if watch_reply is not None:
                from hearth_nb.watch.privacy import redact_watch_text

                safe_watch_request = redact_watch_text(user_text, omit_query=True)
                traced.user_message = safe_watch_request
                await provider.aclose()
                set_reminder_turn_context(None)
                if nb_briefing_enabled():
                    set_briefing_turn_context(None)
                if traced.enabled:
                    traced.final_reply = watch_reply
                    traced.tools_invoked = ["watch_page"]
                _remember_turn(history, safe_watch_request, watch_reply)
                return watch_reply

        from hearth_nb.fetch_relevance import bind_fetch_turn_context, reset_fetch_turn_context

        fetch_ctx = bind_fetch_turn_context(
            user_query=user_text,
            num_ctx=settings.ollama_num_ctx,
        )
        integrity = HearthIntegrityHook(registry, state, channel_deliveries=channel_deliveries)
        tracing_hook = TracingHook(
            traced,
            model_name=settings.ollama_model,
            num_ctx=settings.ollama_num_ctx,
            registry=registry,
            tool_profile=turn_route.tool_profile,
            intent=intent_label,
        )
        if trace_user_line == SEND_TRACE_USER_MESSAGE:
            tracing_hook.note_misrouted_outbound_send_redaction()
        user_message_for_model = model_user_text if model_user_text is not None else user_text
        if meal is not None:
            research_tool = None
            if (
                meal.urls and model_user_text is None and doc_view is None
                and "research_web_page" in registry.tool_names
                and (turn_route.tool_allowlist is None or "research_web_page" in turn_route.tool_allowlist)
            ):
                research_tool = registry.get("research_web_page")
            try:
                reply = await run_meal_turn(
                    meal, user_text, provider=provider, settings=settings, memory=memory_store,
                    chat_id=chat_id, source_message_id=source_message_id, file_context=file_context,
                    document_excerpt=doc_view.excerpt if doc_view else None,
                    reply_target_text=reply_target_text, state=state, tracing_hook=tracing_hook,
                    tool_profile=turn_route.tool_profile, research_tool=research_tool,
                )
            finally:
                await provider.aclose()
                set_reminder_turn_context(None)
                set_briefing_turn_context(None)
                reset_fetch_turn_context(fetch_ctx)
            if traced.enabled:
                traced.final_reply = reply
                traced.tools_invoked = list(tracing_hook.tools_invoked)
            _remember_turn(history, user_text, reply, state=state, doc_view=doc_view, file_context=file_context)
            return reply
        # HEA-99: fixed path, ahead of URL prefetch so links in a reply are never fetched.
        if nb_mail_draft_enabled() and model_user_text is None and doc_view is None:
            from hearth_nb.mail.drafts import DRAFT_TOOL_NAME, handle_draft_turn

            draft_reply = await to_thread_with_context(
                handle_draft_turn, user_text, chat_id=chat_id, data_dir=settings.data_dir
            )
            if draft_reply is not None:
                draft_reply = redact_secrets(draft_reply)
                tracing_hook.record_deterministic_tool(DRAFT_TOOL_NAME)
                await provider.aclose()
                set_reminder_turn_context(None)
                if nb_briefing_enabled():
                    set_briefing_turn_context(None)
                reset_fetch_turn_context(fetch_ctx)
                if traced.enabled:
                    traced.final_reply = draft_reply
                    traced.tools_invoked = list(tracing_hook.tools_invoked)
                _remember_turn(history, user_text, draft_reply)
                return draft_reply
        from hearth_nb import package_tracking  # HEA-100: fixed path, no model

        if package_tracking.package_tracking_enabled() and model_user_text is None and doc_view is None:
            package_reply = await package_tracking.handle_package_turn(
                user_text, chat_id=chat_id, data_dir=settings.data_dir
            )
            if package_reply is not None:
                tracing_hook.record_deterministic_tool(package_tracking.TOOL_NAME)
                await provider.aclose()
                set_reminder_turn_context(None)
                if nb_briefing_enabled():
                    set_briefing_turn_context(None)
                reset_fetch_turn_context(fetch_ctx)
                if traced.enabled:
                    traced.final_reply = package_reply
                    traced.tools_invoked = list(tracing_hook.tools_invoked)
                _remember_turn(history, user_text, package_reply)
                return package_reply
        if model_user_text is None and doc_view is None:
            from hearth_nb.prompts.loader import web_research_enabled_from_env
            from hearth_nb.url_prefetch import url_prefetch_enabled, url_prefetch_user_message

            if url_prefetch_enabled():
                research_tool = (
                    registry.get("research_web_page")
                    if registry is not None and "research_web_page" in registry.tool_names
                    else None
                )
                prefetch = await url_prefetch_user_message(
                    user_text,
                    tool_profile=turn_route.tool_profile,
                    web_research_enabled=web_research_enabled_from_env(),
                    tracing_hook=tracing_hook,
                    integrity_state=state,
                    research_tool=research_tool,
                    num_ctx=settings.ollama_num_ctx,
                )
                if prefetch is not None:
                    user_message_for_model = prefetch.model_user_text
        from hearth_nb.notebook.chat_hook import try_notebook_early_reply
        from hearth_nb.tools.gated import bind_agent_event_loop

        notebook_reply = try_notebook_early_reply(
            user_text,
            data_dir=settings.data_dir,
            chat_id=chat_id,
            source_message_id=source_message_id,
        )
        if notebook_reply is not None:
            finalized = finalize_turn_reply(
                user_text,
                notebook_reply,
                tool_results=state.tool_results,
                memory=state.memory or document_memory_store(settings.data_dir),
                pattern_saved=state.pattern_saved,
            )
            await provider.aclose()
            set_reminder_turn_context(None)
            if traced.enabled:
                traced.final_reply = finalized
                traced.tools_invoked = list(tracing_hook.tools_invoked)
            _remember_turn(
                history, user_text, finalized, state=state, doc_view=doc_view, file_context=file_context
            )
            return finalized

        from hearth_nb.weather_turn import apply_weather_time_early_reply

        weather_early = await apply_weather_time_early_reply(user_text)
        if weather_early is not None:
            tracing_hook.record_deterministic_tool("weather_time", result=weather_early.reply)
            finalized = finalize_turn_reply(
                user_text,
                weather_early.reply,
                tool_results=state.tool_results,
                memory=state.memory,
                pattern_saved=state.pattern_saved,
            )
            await provider.aclose()
            set_reminder_turn_context(None)
            if traced.enabled:
                traced.final_reply = finalized
                traced.tools_invoked = list(tracing_hook.tools_invoked)
            _remember_turn(
                history, user_text, finalized, state=state, doc_view=doc_view, file_context=file_context
            )
            return finalized

        from hearth_nb.research_turn import apply_research_turn_early_reply

        research_early = await apply_research_turn_early_reply(
            user_text,
            settings=settings,
            chat_id=chat_id,
            source_message_id=source_message_id,
            tracing_hook=tracing_hook,
        )
        if research_early is not None:
            tracing_hook.record_deterministic_tool("research_report", result=research_early.reply)
            finalized = finalize_turn_reply(
                user_text,
                research_early.reply,
                tool_results=state.tool_results,
                memory=state.memory,
                pattern_saved=state.pattern_saved,
            )
            await provider.aclose()
            set_reminder_turn_context(None)
            if traced.enabled:
                traced.final_reply = finalized
                traced.tools_invoked = list(tracing_hook.tools_invoked)
            _remember_turn(
                history, user_text, finalized, state=state, doc_view=doc_view, file_context=file_context
            )
            return finalized

        pref_setup = await apply_preference_turn_before_agent(
            user_text,
            settings=settings,
            registry=registry,
            state=state,
            tracing_hook=tracing_hook,
        )
        mem_token = pref_setup.memory_token

        from hearth_nb.everyday_turn import apply_everyday_turn_before_agent

        everyday_setup = apply_everyday_turn_before_agent(
            user_text,
            data_dir=settings.data_dir,
            tracing_hook=tracing_hook,
        )
        if everyday_setup.early_reply is not None:
            finalized = finalize_turn_reply(
                user_text,
                everyday_setup.early_reply,
                tool_results=state.tool_results,
                memory=state.memory,
                pattern_saved=state.pattern_saved,
            )
            reset_preference_turn_memory(mem_token)
            await provider.aclose()
            set_reminder_turn_context(None)
            if traced.enabled:
                traced.final_reply = finalized
                traced.tools_invoked = list(tracing_hook.tools_invoked)
            _remember_turn(
                history, user_text, finalized, state=state, doc_view=doc_view, file_context=file_context
            )
            return finalized

        from hearth_nb.spreadsheet_make_turn import try_make_spreadsheet_turn

        made_sheet = await try_make_spreadsheet_turn(
            user_text,
            settings=settings,
            chat_id=chat_id,
            state=state,
            tracing_hook=tracing_hook,
            source_message_id=source_message_id,
            channel=trace_channel,
            just_sent=inbound_document_view is not None,
            reply_target_text=reply_target_text,
        )
        if made_sheet is not None:
            finalized = finalize_turn_reply(
                user_text,
                made_sheet,
                tool_results=state.tool_results,
                memory=state.memory,
                pattern_saved=state.pattern_saved,
            )
            reset_preference_turn_memory(mem_token)
            await provider.aclose()
            set_reminder_turn_context(None)
            if nb_briefing_enabled():
                set_briefing_turn_context(None)
            if traced.enabled:
                traced.final_reply = finalized
                traced.tools_invoked = list(tracing_hook.tools_invoked)
            reset_fetch_turn_context(fetch_ctx)
            _remember_turn(
                history, user_text, finalized, state=state, doc_view=doc_view, file_context=file_context
            )
            return finalized

        from hearth_nb.spreadsheet_turn import apply_spreadsheet_turn_before_agent

        sheet_setup = apply_spreadsheet_turn_before_agent(
            user_text,
            settings=settings,
            chat_id=chat_id,
            doc_view=doc_view,
            tracing_hook=tracing_hook,
        )
        if sheet_setup.early_reply is not None:
            sheet_body = sheet_setup.early_reply
            if doc_view is not None:
                from hearth_nb.documents.prompt import compose_document_reply

                sheet_body = compose_document_reply(
                    filename=doc_view.filename,
                    part_label_text=doc_view.part_label,
                    model_reply=sheet_setup.early_reply,
                    kept=False,
                    at_end=doc_view.at_end,
                )
            finalized = finalize_turn_reply(
                user_text,
                sheet_body,
                tool_results=state.tool_results,
                memory=state.memory,
                pattern_saved=state.pattern_saved,
            )
            reset_preference_turn_memory(mem_token)
            await provider.aclose()
            set_reminder_turn_context(None)
            if nb_briefing_enabled():
                set_briefing_turn_context(None)
            if traced.enabled:
                traced.final_reply = finalized
                traced.tools_invoked = list(tracing_hook.tools_invoked)
            reset_fetch_turn_context(fetch_ctx)
            _remember_turn(
                history, user_text, finalized, state=state, doc_view=doc_view, file_context=file_context
            )
            return finalized

        from hearth_nb.send_turn import apply_send_turn_before_agent

        send_setup = await apply_send_turn_before_agent(
            user_text,
            turn_route=turn_route,
            registry=registry,
            state=state,
            tracing_hook=tracing_hook,
        )
        if send_setup.early_reply is not None:
            finalized = finalize_turn_reply(
                user_text,
                send_setup.early_reply,
                tool_results=state.tool_results,
                memory=state.memory,
                pattern_saved=state.pattern_saved,
            )
            reset_preference_turn_memory(mem_token)
            await provider.aclose()
            set_reminder_turn_context(None)
            send_redact = _send_privacy_redaction_for_turn(state, tracing_hook)
            if traced.enabled:
                if send_redact:
                    mark_send_trace_user_message_redacted(traced)
                    traced.final_reply = redact_send_trace_final_reply(
                        finalized, is_send_turn=True
                    )
                else:
                    traced.final_reply = finalized
                traced.tools_invoked = list(tracing_hook.tools_invoked)
            _remember_turn(
                history,
                user_text,
                finalized,
                state=state,
                doc_view=doc_view,
                file_context=file_context,
                redact_send_history=send_redact,
            )
            return finalized

        if pref_setup.early_reply is not None:
            finalized = finalize_turn_reply(
                user_text,
                pref_setup.early_reply,
                tool_results=state.tool_results,
                memory=state.memory,
                pattern_saved=state.pattern_saved,
            )
            reset_preference_turn_memory(mem_token)
            await provider.aclose()
            set_reminder_turn_context(None)
            if nb_briefing_enabled():
                set_briefing_turn_context(None)
            if traced.enabled:
                traced.final_reply = finalized
                traced.tools_invoked = list(tracing_hook.tools_invoked)
            reset_fetch_turn_context(fetch_ctx)
            record_why_for_completed_turn(
                user_text=user_text,
                tool_results=state.tool_results,
                pref_store=pref_setup.store,
                early_reply=True,
                doc_filename=doc_view.filename if doc_view is not None else None,
            )
            _remember_turn(
                history, user_text, finalized, state=state, doc_view=doc_view, file_context=file_context
            )
            return finalized

        if pref_setup.model_user_text is not None:
            user_message_for_model = pref_setup.model_user_text

        from hearth_nb.rewrite_turn import apply_rewrite_turn_setup

        rewrite_setup = apply_rewrite_turn_setup(
            user_text,
            turn_route,
            reply_target_text=reply_target_text,
        )
        if rewrite_setup.model_user_text is not None:
            user_message_for_model = rewrite_setup.model_user_text

        if skill_loader.skills_enabled_from_env():
            skill_rt = skill_loader.skill_runtime_for_data_dir(settings.data_dir)
            skill_setup = await apply_skill_turn_before_agent(
                user_text,
                settings=settings,
                registry=registry,
                skill_registry=skill_rt.registry,
                tracing_hook=tracing_hook,
                approval_gate=approval_gate,
                chat_id=chat_id,
            )
            if skill_setup.early_reply is not None:
                finalized = finalize_turn_reply(
                    user_text,
                    skill_setup.early_reply,
                    tool_results=state.tool_results,
                    memory=state.memory,
                    pattern_saved=state.pattern_saved,
                )
                reset_preference_turn_memory(mem_token)
                await provider.aclose()
                set_reminder_turn_context(None)
                if traced.enabled:
                    traced.final_reply = finalized
                    traced.tools_invoked = list(tracing_hook.tools_invoked)
                _remember_turn(
                    history, user_text, finalized, state=state, doc_view=doc_view, file_context=file_context
                )
                return finalized
            if skill_setup.model_user_text is not None:
                user_message_for_model = skill_setup.model_user_text

        loop_token = bind_agent_event_loop(asyncio.get_running_loop())
        hook = CompositeHook([integrity, tracing_hook])
        runtime = LLMRuntime.capture(
            provider,
            config.agents.defaults.model,
            context_window_tokens=config.agents.defaults.context_window_tokens,
        )
        messages: list[dict[str, Any]] = []
        if system_prompt is not None and system_prompt.strip():
            composed = system_prompt.strip()
        else:
            wire_tools = offered_tool_names(registry) if registry.tool_names else []
            skills_section = None
            if skill_loader.skills_enabled_from_env():
                skills_section = skill_loader.format_enabled_skills_prompt(
                    skill_loader.skill_runtime_for_data_dir(settings.data_dir)
                )
            composed = compose_hearth_system_prompt(
                settings,
                offered_tool_names=wire_tools,
                skills_section=skills_section,
                hearth_db=pref_setup.store,
            )
        integrity._system_prompt = composed
        log_turn_system_prompt(composed)
        messages.append({"role": "system", "content": composed})
        if doc_view is not None:
            for content in user_messages_for_document_view(doc_view):
                messages.append({"role": "user", "content": content})
        elif file_context:
            from hearth_nb.documents.prompt import web_plus_document_task_suffix

            messages.append({"role": "user", "content": file_context})
            web_suffix = web_plus_document_task_suffix(user_text)
            model_line = user_message_for_model
            if web_suffix:
                model_line = f"{model_line}\n\n{web_suffix}"
            messages.append({"role": "user", "content": model_line})
        else:
            messages.append({"role": "user", "content": user_message_for_model})
        spec = AgentRunSpec(
            initial_messages=messages,
            tools=registry,
            runtime=runtime,
            max_iterations=6,
            max_tool_result_chars=4000,
            hook=hook,
            consolidate_history=_keep_history,
            workspace=config.workspace_path,
            session_key="hearth-nb",
        )
        saw_untrusted_history = False
        try:
            from hearth_nb.intent_router import TurnIntent

            replay: list[dict[str, Any]] = []
            # Rewrite turns must not see prior chat (HEA-107). Thread history still
            # replays for other no-tool turns that omit channel prior_messages (HEA-81).
            if turn_route.turn_intent != TurnIntent.REWRITE_TRANSLATE:
                # One replay source. Stored thread history wins so prior rows are not sent again.
                if history is not None and history.messages(10**12, system_prompt=composed):
                    used = estimate_turn_prompt_tokens(messages, registry.get_definitions())
                    room = effective_turn_budget_tokens(settings.ollama_num_ctx) - used
                    budget_chars = max(0, estimated_tokens_to_chars(room))
                    replay = history.messages(budget_chars, system_prompt=composed)
                    saw_untrusted_history = history.replay_contains_untrusted(budget_chars)
                elif not turn_route.omit_model_history:
                    replay = replay_text_messages(
                        prior_messages or (), system_prompt=composed
                    )
            if replay:
                messages[1:1] = replay
            result = await AgentRunner().run(spec)
            if doc_view is not None and result.final_content:
                from hearth_nb.documents.grounding import (
                    document_grounding_strict_retry_message,
                    enforce_document_answer_grounding,
                )

                grounded, needs_retry = enforce_document_answer_grounding(
                    result.final_content,
                    document_excerpt=doc_view.excerpt,
                    user_text=user_text,
                )
                if needs_retry:
                    retry_messages = list(messages)
                    retry_messages.append({"role": "assistant", "content": grounded})
                    retry_messages.append(
                        {
                            "role": "user",
                            "content": document_grounding_strict_retry_message(
                                user_text
                            ),
                        }
                    )
                    retry_spec = AgentRunSpec(
                        initial_messages=retry_messages,
                        tools=registry,
                        runtime=runtime,
                        max_iterations=1,
                        max_tool_result_chars=spec.max_tool_result_chars,
                        hook=hook,
                        consolidate_history=_keep_history,
                        workspace=config.workspace_path,
                        session_key="hearth-nb",
                    )
                    result = await AgentRunner().run(retry_spec)
                    if result.final_content:
                        grounded, _ = enforce_document_answer_grounding(
                            result.final_content,
                            document_excerpt=doc_view.excerpt,
                            user_text=user_text,
                            allow_retry=False,
                        )
                result.final_content = grounded
        finally:
            from hearth_nb.tools.gated import _AGENT_LOOP

            reset_preference_turn_memory(mem_token)
            _AGENT_LOOP.reset(loop_token)
            await provider.aclose()
            set_reminder_turn_context(None)
            if (os.environ.get("HEARTH_NB_BROWSER_ENABLED") or "").strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }:
                from hearth_nb.browser.runtime import close_browser_turn_session

                await close_browser_turn_session()
            reset_fetch_turn_context(fetch_ctx)
            if nb_briefing_enabled():
                set_briefing_turn_context(None)
        update_turn(tools_invoked=list(tracing_hook.tools_invoked))
        if doc_view is not None and result.final_content is not None:
            from hearth_nb.documents.prompt import compose_document_reply

            result.final_content = compose_document_reply(
                filename=doc_view.filename,
                part_label_text=doc_view.part_label,
                model_reply=result.final_content,
                kept=False,
                at_end=doc_view.at_end,
            )
        send_history_redact = _send_privacy_redaction_for_turn(state, tracing_hook)
        if traced.enabled and result.final_content is not None:
            if send_history_redact:
                mark_send_trace_user_message_redacted(traced)
                traced.final_reply = redact_send_trace_final_reply(
                    result.final_content, is_send_turn=True
                )
            else:
                traced.final_reply = result.final_content
            traced.tools_invoked = list(tracing_hook.tools_invoked)
        record_why_for_completed_turn(
            user_text=user_text,
            tool_results=state.tool_results,
            pref_store=pref_setup.store,
            early_reply=False,
            doc_filename=doc_view.filename if doc_view is not None else None,
        )
        if result.final_content:
            if not result.error:
                _remember_turn(
                    history,
                    user_text,
                    result.final_content,
                    state=state,
                    doc_view=doc_view,
                    file_context=file_context,
                    carry_untrusted=saw_untrusted_history,
                    redact_send_history=send_history_redact,
                )
            return result.final_content
        if result.error:
            raise RuntimeError(result.error)
        return ""
