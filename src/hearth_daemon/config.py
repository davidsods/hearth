"""Configuration for the Hearth daemon (env / .env)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator

from hearth_daemon.ollama_keep_alive import DEFAULT_KEEP_ALIVE, validate_keep_alive
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables or a local `.env` file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # Channel hub — enable one or more adapters (at least one required to run).
    channel_telegram_enabled: bool = Field(
        default=True,
        validation_alias="HEARTH_CHANNEL_TELEGRAM_ENABLED",
    )
    channel_imessage_enabled: bool = Field(
        default=False,
        validation_alias="HEARTH_CHANNEL_IMESSAGE_ENABLED",
    )
    channel_whatsapp_enabled: bool = Field(
        default=False,
        validation_alias="HEARTH_CHANNEL_WHATSAPP_ENABLED",
    )

    # Telegram
    telegram_bot_token: str | None = Field(
        default=None,
        validation_alias="HEARTH_TELEGRAM_BOT_TOKEN",
        description="BotFather token for the Hearth Telegram bot.",
    )
    telegram_allowed_chat_ids: Annotated[list[int], NoDecode] = Field(
        default_factory=list,
        validation_alias="HEARTH_TELEGRAM_ALLOWED_CHAT_IDS",
        description=(
            "Comma-separated Telegram chat IDs allowed to talk to Hearth. "
            "Empty deny-by-default unless HEARTH_TELEGRAM_ALLOW_UNRESTRICTED=true."
        ),
    )
    telegram_allow_unrestricted: bool = Field(
        default=False,
        validation_alias="HEARTH_TELEGRAM_ALLOW_UNRESTRICTED",
        description=(
            "If true, an empty allowlist accepts every chat (local dogfooding only). "
            "Default false = deny-by-default."
        ),
    )
    telegram_bot_api_base_url: str | None = Field(
        default=None,
        validation_alias="HEARTH_TELEGRAM_BOT_API_BASE",
        description=(
            "Optional override for the Telegram Bot API root (for hermetic tests or "
            "a local Bot API server). Token is still appended by the client library."
        ),
    )

    # Ollama (local OpenAI-compatible API — no cloud LLM calls)
    ollama_base_url: str = Field(
        default="http://127.0.0.1:11434/v1",
        validation_alias="HEARTH_OLLAMA_BASE_URL",
    )
    ollama_model: str = Field(
        default="llama3.2",
        validation_alias="HEARTH_OLLAMA_MODEL",
    )
    ollama_num_ctx: int = Field(
        default=4096,
        validation_alias="HEARTH_OLLAMA_NUM_CTX",
        description="Model context length (from Hearth Ollama variant / install tier).",
    )
    ollama_api_key: str = Field(
        default="ollama",
        validation_alias="HEARTH_OLLAMA_API_KEY",
        description="Placeholder key required by the OpenAI client; Ollama ignores it.",
    )
    ollama_keep_alive: str = Field(
        default=DEFAULT_KEEP_ALIVE,
        validation_alias="HEARTH_OLLAMA_KEEP_ALIVE",
        description=(
            "Ollama keep_alive for inference and preload (e.g. 30m, 1h, -1). "
            "Keeps the model loaded across normal chat gaps without per-turn guessing."
        ),
    )
    ollama_preload_on_startup: bool = Field(
        default=True,
        validation_alias="HEARTH_OLLAMA_PRELOAD_ON_STARTUP",
        description="When true, warm-load the model at daemon startup via Ollama preload API.",
    )
    intent_router_mode: str = Field(
        default="hybrid",
        validation_alias="HEARTH_INTENT_ROUTER",
        description=(
            "Intent routing: deterministic (keywords only), ollama (JSON schema), "
            "or hybrid (deterministic when confident, else Ollama)."
        ),
    )
    ollama_reasoning_effort: str | None = Field(
        default=None,
        validation_alias="HEARTH_OLLAMA_REASONING_EFFORT",
        description=(
            "Optional reasoning effort sent as reasoning_effort "
            "(gpt-oss: low|medium|high; unset = Ollama default). Ignored by non-reasoning models."
        ),
    )

    # Local data (SQLite memory) — no network ports opened by the daemon itself
    data_dir: Path = Field(
        default=Path("data"),
        validation_alias="HEARTH_DATA_DIR",
        description="Directory for SQLite memory and other local state.",
    )

    log_level: str = Field(default="INFO", validation_alias="HEARTH_LOG_LEVEL")

    user_timezone: str = Field(
        default="America/Los_Angeles",
        validation_alias="HEARTH_USER_TIMEZONE",
        description="IANA timezone for reminder due times when no preference is set.",
    )

    mcp_config_path: Path | None = Field(
        default=None,
        validation_alias="HEARTH_MCP_CONFIG_PATH",
        description="Optional path to MCP allow-list JSON/TOML (default: Application Support).",
    )

    # HEA-77 — local-only per-turn tracing (on by default; never leaves the Mac)
    tracing_enabled: bool = Field(
        default=True,
        validation_alias="HEARTH_TRACING",
        description="Record a local trace per turn in HEARTH_DATA_DIR/traces.db (0 = off).",
    )
    tracing_max_turns: int = Field(
        default=500,
        validation_alias="HEARTH_TRACING_MAX_TURNS",
        description="Keep at most this many traced turns.",
    )
    tracing_max_mb: float = Field(
        default=50.0,
        validation_alias="HEARTH_TRACING_MAX_MB",
        description="Size cap for traces.db; oldest half is dropped when exceeded.",
    )

    # M7 — local-only crash reports (opt-in; no network upload)
    crash_reporting_enabled: bool = Field(
        default=False,
        validation_alias="HEARTH_CRASH_REPORTING_ENABLED",
    )
    crash_reporting_max_files: int = Field(
        default=20,
        validation_alias="HEARTH_CRASH_REPORTING_MAX_FILES",
        description="Retain at most this many crash-*.json files under HEARTH_DATA_DIR.",
    )

    # M3 — core tools (least-privilege defaults)
    file_search_roots: Annotated[list[Path], NoDecode] = Field(
        default_factory=list,
        validation_alias="HEARTH_FILE_SEARCH_ROOTS",
        description="Optional comma-separated roots for file search; empty = platform default.",
    )
    web_research_enabled: bool = Field(
        default=True,
        validation_alias="HEARTH_WEB_RESEARCH_ENABLED",
    )
    reminders_enabled: bool = Field(
        default=False,
        validation_alias="HEARTH_REMINDERS_ENABLED",
        description=(
            "When true, offer reminder tools and persist reminders in hearth.db (HEA-48). "
            "Default false until Mac eval and Telegram round trips pass on main."
        ),
    )
    web_research_max_bytes: int = Field(
        default=512_000,
        validation_alias="HEARTH_WEB_RESEARCH_MAX_BYTES",
    )

    # Inbound documents (Telegram attachments). Files stay on this Mac.
    document_max_bytes: int = Field(
        default=8 * 1024 * 1024,
        validation_alias="HEARTH_DOCUMENT_MAX_BYTES",
        description="Max inbound document size in bytes (default 8 MiB).",
    )
    document_max_pages: int = Field(
        default=40,
        validation_alias="HEARTH_DOCUMENT_MAX_PAGES",
        description="Max PDF pages extracted from one inbound document.",
    )
    document_max_stored_chars: int = Field(
        default=200_000,
        validation_alias="HEARTH_DOCUMENT_MAX_STORED_CHARS",
        description="Max extracted characters kept for follow-up questions.",
    )
    document_extract_timeout_sec: float = Field(
        default=20.0,
        validation_alias="HEARTH_DOCUMENT_EXTRACT_TIMEOUT_SEC",
    )

    # iMessage (macOS — see docs/imessage.md)
    imessage_inbox_path: Path = Field(
        default=Path("data/imessage-inbox.jsonl"),
        validation_alias="HEARTH_IMESSAGE_INBOX_PATH",
        description="JSONL inbox written by Hearth.app bridge on macOS.",
    )
    imessage_allowed_handles: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        validation_alias="HEARTH_IMESSAGE_ALLOWED_HANDLES",
        description="Comma-separated phone/email handles allowed to talk to Hearth.",
    )
    imessage_allow_unrestricted: bool = Field(
        default=False,
        validation_alias="HEARTH_IMESSAGE_ALLOW_UNRESTRICTED",
    )
    imessage_poll_seconds: float = Field(
        default=2.0,
        validation_alias="HEARTH_IMESSAGE_POLL_SECONDS",
    )

    # WhatsApp Business Cloud API (see docs/whatsapp-setup.md)
    whatsapp_access_token: str | None = Field(
        default=None,
        validation_alias="HEARTH_WHATSAPP_ACCESS_TOKEN",
    )
    whatsapp_phone_number_id: str | None = Field(
        default=None,
        validation_alias="HEARTH_WHATSAPP_PHONE_NUMBER_ID",
    )
    whatsapp_verify_token: str | None = Field(
        default=None,
        validation_alias="HEARTH_WHATSAPP_VERIFY_TOKEN",
        description="Shared secret for Meta webhook verification (you choose this value).",
    )
    whatsapp_app_secret: str | None = Field(
        default=None,
        validation_alias="HEARTH_WHATSAPP_APP_SECRET",
        description="Meta app secret for X-Hub-Signature-256 webhook validation.",
    )
    whatsapp_graph_base_url: str = Field(
        default="https://graph.facebook.com/v21.0",
        validation_alias="HEARTH_WHATSAPP_GRAPH_BASE_URL",
    )
    whatsapp_allowed_senders: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        validation_alias="HEARTH_WHATSAPP_ALLOWED_SENDERS",
        description="Comma-separated WhatsApp user ids (phone numbers without +).",
    )
    whatsapp_allow_unrestricted: bool = Field(
        default=False,
        validation_alias="HEARTH_WHATSAPP_ALLOW_UNRESTRICTED",
    )
    whatsapp_webhook_enabled: bool = Field(
        default=True,
        validation_alias="HEARTH_WHATSAPP_WEBHOOK_ENABLED",
    )
    whatsapp_webhook_host: str = Field(
        default="127.0.0.1",
        validation_alias="HEARTH_WHATSAPP_WEBHOOK_HOST",
    )
    whatsapp_webhook_port: int = Field(
        default=8765,
        validation_alias="HEARTH_WHATSAPP_WEBHOOK_PORT",
    )
    whatsapp_webhook_path: str = Field(
        default="/webhook",
        validation_alias="HEARTH_WHATSAPP_WEBHOOK_PATH",
    )

    @field_validator("ollama_keep_alive", mode="before")
    @classmethod
    def _validate_ollama_keep_alive(cls, value: object) -> str:
        if value is None:
            return DEFAULT_KEEP_ALIVE
        text = str(value).strip()
        return validate_keep_alive(text)

    @field_validator("telegram_allowed_chat_ids", mode="before")
    @classmethod
    def _parse_chat_ids(cls, value: object) -> object:
        if value is None or value == "":
            return []
        if isinstance(value, list):
            return value
        if isinstance(value, int):
            return [value]
        if isinstance(value, str):
            parts = [p.strip() for p in value.split(",") if p.strip()]
            return [int(p) for p in parts]
        return value

    @field_validator("data_dir", mode="before")
    @classmethod
    def _parse_data_dir(cls, value: object) -> object:
        if value is None or value == "":
            return Path("data")
        return value

    @field_validator("imessage_allowed_handles", mode="before")
    @classmethod
    def _parse_handles(cls, value: object) -> object:
        if value is None or value == "":
            return []
        if isinstance(value, list):
            return [str(v).strip() for v in value if str(v).strip()]
        if isinstance(value, str):
            return [p.strip() for p in value.split(",") if p.strip()]
        return value

    @field_validator("whatsapp_allowed_senders", mode="before")
    @classmethod
    def _parse_whatsapp_senders(cls, value: object) -> object:
        if value is None or value == "":
            return []
        if isinstance(value, list):
            return [str(v).strip() for v in value if str(v).strip()]
        if isinstance(value, str):
            return [p.strip() for p in value.split(",") if p.strip()]
        return value

    @field_validator("imessage_inbox_path", mode="before")
    @classmethod
    def _parse_imessage_inbox(cls, value: object) -> object:
        if value is None or value == "":
            return Path("data/imessage-inbox.jsonl")
        return value

    @field_validator("file_search_roots", mode="before")
    @classmethod
    def _parse_file_search_roots(cls, value: object) -> object:
        if value is None or value == "":
            return []
        if isinstance(value, list):
            return [Path(p) for p in value]
        if isinstance(value, (str, Path)):
            parts = [p.strip() for p in str(value).split(",") if p.strip()]
            return [Path(p) for p in parts]
        return value

    def require_telegram_token(self) -> str:
        token = (self.telegram_bot_token or "").strip()
        if not token:
            raise MissingConfigError(
                "Missing Telegram bot token. Set HEARTH_TELEGRAM_BOT_TOKEN "
                "(see .env.example). Create a bot with @BotFather, then restart Hearth."
            )
        return token

    def sqlite_path(self) -> Path:
        return Path(self.data_dir) / "hearth.db"

    def skills_dir(self) -> Path:
        """User-writable directory for enabled skill packages (manifest + SKILL.md)."""
        return Path(self.data_dir) / "skills"

    def telegram_chat_allowed(self, chat_id: int) -> bool:
        """Deny-by-default: empty allowlist rejects unless unrestricted dogfood flag is set."""
        allowed = self.telegram_allowed_chat_ids
        if allowed:
            return chat_id in allowed
        return self.telegram_allow_unrestricted

    def enabled_channels(self) -> list[str]:
        names: list[str] = []
        if self.channel_telegram_enabled:
            names.append("telegram")
        if self.channel_imessage_enabled:
            names.append("imessage")
        if self.channel_whatsapp_enabled:
            names.append("whatsapp")
        return names

    def require_whatsapp_access_token(self) -> str:
        token = (self.whatsapp_access_token or "").strip()
        if not token:
            raise MissingConfigError(
                "Missing HEARTH_WHATSAPP_ACCESS_TOKEN (Meta Business → WhatsApp → API setup)."
            )
        return token

    def require_whatsapp_phone_number_id(self) -> str:
        phone_id = (self.whatsapp_phone_number_id or "").strip()
        if not phone_id:
            raise MissingConfigError(
                "Missing HEARTH_WHATSAPP_PHONE_NUMBER_ID from the WhatsApp Cloud API dashboard."
            )
        return phone_id

    def require_whatsapp_verify_token(self) -> str:
        token = (self.whatsapp_verify_token or "").strip()
        if not token:
            raise MissingConfigError(
                "Missing HEARTH_WHATSAPP_VERIFY_TOKEN — choose a secret string for webhook verify."
            )
        return token

    def require_whatsapp_app_secret(self) -> str:
        secret = (self.whatsapp_app_secret or "").strip()
        if not secret:
            raise MissingConfigError(
                "Missing HEARTH_WHATSAPP_APP_SECRET — copy App secret from Meta for Developers "
                "→ your app → App settings → Basic (needed for webhook signature checks)."
            )
        return secret

    def require_imessage_enabled_config(self) -> None:
        if not self.imessage_allowed_handles and not self.imessage_allow_unrestricted:
            raise MissingConfigError(
                "iMessage is enabled but no allowlist is set. Configure "
                "HEARTH_IMESSAGE_ALLOWED_HANDLES or, for local dogfooding only, "
                "HEARTH_IMESSAGE_ALLOW_UNRESTRICTED=true."
            )

    def require_whatsapp_enabled_config(self) -> None:
        self.require_whatsapp_access_token()
        self.require_whatsapp_phone_number_id()
        if self.whatsapp_webhook_enabled:
            self.require_whatsapp_verify_token()
            self.require_whatsapp_app_secret()
        if not self.whatsapp_allowed_senders and not self.whatsapp_allow_unrestricted:
            raise MissingConfigError(
                "WhatsApp is enabled but no allowlist is set. Configure "
                "HEARTH_WHATSAPP_ALLOWED_SENDERS or HEARTH_WHATSAPP_ALLOW_UNRESTRICTED=true."
            )

    def mcp_config_path_resolved(self) -> Path | None:
        """Explicit HEARTH_MCP_CONFIG_PATH or None to use Application Support defaults."""
        if self.mcp_config_path is not None:
            return self.mcp_config_path
        return None


class MissingConfigError(RuntimeError):
    """Raised when required configuration is absent."""
