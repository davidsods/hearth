"""In-memory nanobot app: loopback Ollama, Hearth tools on the provider request.

Tool turns use temperature 0.2. ``num_ctx`` is ``HEARTH_OLLAMA_NUM_CTX`` when set,
otherwise the installer's RAM tier (48 GiB -> 32768). ``keep_alive`` is the
settings value (default ``30m``). ``HEARTH_OLLAMA_PRELOAD_ON_STARTUP`` triggers
``warmup_ollama``. Qwen 4 is the default on Macs with at least 48 GiB of RAM.
Nanbeige is the default otherwise. Both default to no thinking. Main never sends
``max_tokens``.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from ipaddress import ip_address
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.config.home import set_home_path
from nanobot.config.schema import Config
from nanobot.providers.generation import GenerationSettings
from nanobot.providers.openai_compat_provider import OpenAICompatProvider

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
from hearth_nb import intent_router as _intent_router_mod
from hearth_nb.intent_router_ollama import INTENT_ROUTER_TIMEOUT_SEC_DEFAULT
from hearth_nb.turn_policy import TurnRoute
from hearth_nb.integrity_hook import TurnIntegrityState
from hearth_nb.tracing_hook import TracingHook
from hearth_nb.documents.sheets_flag import sheets_enabled_from_env
from hearth_nb.ollama_keep_alive import DEFAULT_KEEP_ALIVE, validate_keep_alive
from hearth_nb.ollama_runtime import PreloadResult, merge_openai_model_settings, preload_ollama_model
from hearth_nb.mcp.client import mcp_enabled_from_env, resolve_mcp_config_path
from hearth_nb.prompts.loader import estimate_turn_prompt_tokens
from hearth_nb.reminders.runtime import nb_reminders_enabled
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.tools.registry import build_routed_tool_registry
from hearth_nb import tracing as trace_db
from hearth_nb.thread_history import ThreadHistory, thread_history_enabled
from hearth_nb.turn_trace import current_turn

# hearth_daemon.session._TOOL_TURN_TEMPERATURE
async def resolve_turn_route(*args, **kwargs):
    """Indirection so callers and tests use ``app.resolve_turn_route``."""
    return await _intent_router_mod.resolve_turn_route(*args, **kwargs)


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
    intent_router_timeout_sec: float = INTENT_ROUTER_TIMEOUT_SEC_DEFAULT


def load_settings() -> HearthSettings:
    from hearth_nb.mail.fixture import validate_mail_fixture_env
    from hearth_nb.research_fixture import validate_research_fixture_env

    raw_base_url = os.environ.get("HEARTH_OLLAMA_BASE_URL")
    if raw_base_url is None or not raw_base_url.strip():
        raise ValueError(
            "HEARTH_OLLAMA_BASE_URL must be set to a loopback Ollama /v1 URL "
            "(refusing nanobot's remote OpenAI-compatible defaults)"
        )
    ram_env = os.environ.get("HEARTH_INSTALL_RAM_GB", "").strip()
    ram_gb = int(ram_env) if ram_env.isdigit() else detect_physical_ram_gib()
    ollama_model = ollama_model_from_env() or resolve_default_base_ollama_model(
        ram_gb=ram_gb,
        explicit_base_model=ollama_base_model_from_env(),
    )
    reasoning_effort = default_reasoning_effort_for_model(
        ollama_model,
        explicit_effort=ollama_reasoning_effort_from_env(),
    )
    data_dir = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
    validate_mail_fixture_env(data_dir=data_dir)
    fixture_configured = bool(os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip())
    if fixture_configured:
        validate_research_fixture_env(data_dir=data_dir)

    if fixture_configured:
        # HEA-330: use only the resolved path that was validated.
        data_dir = data_dir.resolve()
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
        intent_router_timeout_sec=_parse_intent_router_timeout_sec(),
        data_dir=data_dir,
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


def _parse_intent_router_timeout_sec() -> float:
    raw = os.environ.get("HEARTH_INTENT_ROUTER_TIMEOUT_SEC")
    if raw is None or not raw.strip():
        return INTENT_ROUTER_TIMEOUT_SEC_DEFAULT
    value = float(raw.strip())
    if not math.isfinite(value) or value <= 0:
        raise ValueError("HEARTH_INTENT_ROUTER_TIMEOUT_SEC must be > 0 and finite")
    return value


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
        # Ollama /v1 expects reasoning_effort "none" on the wire; nanobot omits it.
        if effort is not None and str(effort).strip().lower() == "none":
            kwargs["reasoning_effort"] = "none"
        from hearth_nb.provider_request_log import maybe_dump_provider_request

        maybe_dump_provider_request(kwargs)
        return kwargs

    async def chat(  # type: ignore[no-untyped-def]
        self,
        messages,
        tools=None,
        model=None,
        max_tokens=4096,
        temperature=0.7,
        reasoning_effort=None,
        tool_choice=None,
        provider_context=None,
    ):
        from hearth_nb.eval_recorded_reply import next_eval_llm_response

        replay = next_eval_llm_response()
        if replay is not None:
            return replay
        return await super().chat(
            messages,
            tools=tools,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
            tool_choice=tool_choice,
            provider_context=provider_context,
        )

    async def chat_stream(  # type: ignore[no-untyped-def]
        self,
        messages,
        tools=None,
        model=None,
        max_tokens=4096,
        temperature=0.7,
        reasoning_effort=None,
        tool_choice=None,
        on_content_delta=None,
        on_thinking_delta=None,
        on_tool_call_delta=None,
        provider_context=None,
    ):
        from hearth_nb.eval_recorded_reply import next_eval_llm_response

        replay = next_eval_llm_response()
        if replay is not None:
            if replay.content and on_content_delta is not None:
                await on_content_delta(replay.content)
            if replay.tool_calls and on_tool_call_delta is not None:
                for call in replay.tool_calls:
                    await on_tool_call_delta(call.to_openai_tool_call())
            return replay
        return await super().chat_stream(
            messages,
            tools=tools,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
            tool_choice=tool_choice,
            on_content_delta=on_content_delta,
            on_thinking_delta=on_thinking_delta,
            on_tool_call_delta=on_tool_call_delta,
            provider_context=provider_context,
        )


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
    # Explicit settings skip load_settings(); validate the data dir actually used.
    if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
        from hearth_nb.research_fixture import resolve_research_fixture_settings

        settings = resolve_research_fixture_settings(settings)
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


def remember_channel_turn(
    settings: HearthSettings,
    chat_id: str,
    user_text: str,
    reply: str,
    *,
    redact_send_history: bool = False,
) -> None:
    """Store a completed turn that never entered ``chat`` (approval, help)."""
    if not settings.thread_history_enabled or not (reply or "").strip():
        return
    stored_user = user_text
    stored_reply = reply
    if redact_send_history:
        from hearth_nb.send.privacy import (
            redact_send_trace_final_reply,
            redact_send_trace_user_message,
        )

        stored_user = redact_send_trace_user_message(user_text, is_send_turn=True)
        stored_reply = redact_send_trace_final_reply(reply, is_send_turn=True)
    ThreadHistory(settings.data_dir / "nb", str(chat_id), settings.ollama_num_ctx).append(
        stored_user, stored_reply
    )


def _mark_direct_chat_confirm_delivered_if_outbound(
    gate: ApprovalGate | None,
    chat_id: str,
    reply: str,
    *,
    trace_channel: str,
    user_id: str | None,
) -> None:
    """Direct/CLI chat: mark confirm delivery only when the reply is returned to the caller.

    Telegram marks after ``channel.send`` succeeds. iMessage does not deliver approval
    previews. Hermetic eval must not mark here so ``yes`` before delivery stays fail-closed.
    """
    if gate is None or trace_channel in {"telegram", "imessage"} or not user_id:
        return
    from hearth_nb.egress_policy import egress_eval_mode_enabled
    from hearth_nb.send_turn import in_media_caption_turn
    from hearth_nb.shortcut_reply import mark_confirm_delivered_for_outbound_reply

    if egress_eval_mode_enabled() or in_media_caption_turn():
        return
    mark_confirm_delivered_for_outbound_reply(
        gate,
        chat_id,
        reply,
        user_id=user_id,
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
    prefetch_eligible: bool = False,
    telegram_message_ids: tuple[int | None, int | None] | None = None,
    response_message_id: str | None = None,
    reply_target_message_id: str | None = None,
) -> str:
    """Run one chat turn. Trusted direct callers may supply unique IDs for the response and reply target.

    Caller-supplied Telegram IDs are ignored.
    """
    from hearth_nb.browser.takeover import handle_takeover_reply
    from hearth_nb.turn.pipeline import (
        MAC_CHAT_ID_PREFIX, MAC_READ_ONLY_CHANNEL, run_chat_handler_pipeline, run_read_only_chat,
    )
    from hearth_nb.turn.prepare import prepare_turn_context

    if trace_channel == MAC_READ_ONLY_CHANNEL:
        # HEA-693: the trusted Mac entry. Namespace the ID before bootstrap touches any state.
        chat_id = MAC_CHAT_ID_PREFIX + str(chat_id)
    settings, config = bootstrap_hearth_nb(settings)
    if trace_channel == MAC_READ_ONLY_CHANNEL:
        # Telegram approvals share raw IDs.
        return await run_read_only_chat(user_text, chat_id=chat_id, settings=settings, config=config)
    if (takeover_reply := await handle_takeover_reply(
        settings, config, trace_channel, chat_id, user_id, user_text,
        typed=model_user_text is None and inbound_document_view is None and not uploaded_file_context,
    )) is not None:
        return takeover_reply

    from hearth_nb.approvals import _TELEGRAM_REPLY_IDS, bind_approval_user_id
    from hearth_nb.scheduled_tasks.turn import (
        UNSAFE_REQUEST, routine_text_safe, scheduled_turn_should_run, take_routine_choice,
    )
    from hearth_nb.turn.handlers.meeting_prep import begin_direct_meeting_turn

    bind_approval_user_id(str(user_id or ""))
    meeting_choice_turn = begin_direct_meeting_turn(settings.data_dir, trace_channel, chat_id)
    from hearth_nb.send_turn import in_media_caption_turn
    routine_choice = None if in_media_caption_turn() else take_routine_choice(settings.data_dir, trace_channel, chat_id, user_id)
    text_turn = model_user_text is None and inbound_document_view is None and not uploaded_file_context
    from hearth_nb.routine_manager import Owner, take_shown_list
    manager_list = take_shown_list(Owner(settings.data_dir, str(chat_id), str(user_id or "")), user_text)
    if text_turn and routine_choice is not None and not routine_text_safe(user_text):
        return UNSAFE_REQUEST
    if scheduled_turn_should_run(user_text) and not routine_text_safe(user_text):
        from hearth_nb.watch.scheduled import scheduled_watch_request
        if scheduled_watch_request(user_text) is None:
            return UNSAFE_REQUEST
    if text_turn:
        from hearth_nb.finalize_reply import finalize_turn_reply
        from hearth_nb.tools.apple_notes import apple_notes_request

        if notes_request := apple_notes_request(user_text):
            tool, arguments, command = notes_request
            with trace_db.turn_trace(
                settings,
                source="hearth-nb",
                channel=trace_channel,
                chat_id=chat_id,
                user_message=command,
            ) as traced:
                result = await tool.execute(**arguments)
                traced.tools_invoked = [tool.name]
                if result.is_error:
                    traced.status = "error"
            return finalize_turn_reply(user_text, result, tool_results=())
    ctx, approval_pending_reply, approval_redact_send_history, undo_immediate_reply = (
        await prepare_turn_context(
            user_text,
            settings=settings,
            config=config,
            system_prompt=system_prompt,
            registry=registry,
            tool_pool=tool_pool,
            approval_gate=approval_gate,
            chat_id=chat_id,
            prior_messages=prior_messages,
            integrity_state=integrity_state,
            channel_deliveries=channel_deliveries,
            trace_channel=trace_channel,
            model_user_text=model_user_text,
            inbound_document_view=inbound_document_view,
            uploaded_file_context=uploaded_file_context,
            turn_route=turn_route,
            source_message_id=source_message_id,
            reply_target_text=reply_target_text,
            user_id=user_id,
            prefetch_eligible=prefetch_eligible,
            telegram_message_ids=_TELEGRAM_REPLY_IDS.get(),
        )
    )
    from hearth_nb.turn.completion import (
        complete_approval_pending_path,
        reset_prepare_turn_installations,
    )

    if undo_immediate_reply is not None or approval_pending_reply is not None:
        # HEA-331: these returns never reach the pipeline's cleanup owner, so reset in a
        # finally that still runs when the turn is cancelled before or during the reset.
        try:
            await reset_prepare_turn_installations(ctx)
            if undo_immediate_reply is not None:
                reply = undo_immediate_reply
            else:
                assert approval_pending_reply is not None
                reply = await complete_approval_pending_path(
                    ctx,
                    approval_pending_reply,
                    redact_send_history=approval_redact_send_history,
                )
            _mark_direct_chat_confirm_delivered_if_outbound(
                ctx.approval_gate,
                chat_id,
                reply,
                trace_channel=trace_channel,
                user_id=user_id,
            )
            return reply
        finally:
            # Idempotent second reset: covers cancellation before or during the reset above.
            await reset_prepare_turn_installations(ctx)
    try:
        provider = _provider(config, settings)
    except Exception:
        await reset_prepare_turn_installations(ctx)
        raise
    ctx.provider = provider
    if meeting_choice_turn is not None:
        ctx.handler_notes["meeting_choice_turn"] = meeting_choice_turn
    if routine_choice is not None:
        ctx.handler_notes["routine_choice"] = routine_choice
    if manager_list:
        ctx.handler_notes["routine_manager_list"] = manager_list
    ctx.response_message_id = response_message_id
    ctx.reply_target_message_id = reply_target_message_id
    reply = await run_chat_handler_pipeline(ctx)
    _mark_direct_chat_confirm_delivered_if_outbound(
        ctx.approval_gate,
        chat_id,
        reply,
        trace_channel=trace_channel,
        user_id=user_id,
    )
    if meeting_choice_turn is not None:
        meeting_choice_turn[0].complete(reply)
    return reply
