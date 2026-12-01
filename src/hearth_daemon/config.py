"""Configuration for the Hearth daemon (env / .env)."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables or a local `.env` file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Telegram
    telegram_bot_token: str | None = Field(
        default=None,
        validation_alias="HEARTH_TELEGRAM_BOT_TOKEN",
        description="BotFather token for the Hearth Telegram bot.",
    )
    telegram_allowed_chat_ids: list[int] = Field(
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

    # Ollama (local OpenAI-compatible API — no cloud LLM calls)
    ollama_base_url: str = Field(
        default="http://127.0.0.1:11434/v1",
        validation_alias="HEARTH_OLLAMA_BASE_URL",
    )
    ollama_model: str = Field(
        default="llama3.2",
        validation_alias="HEARTH_OLLAMA_MODEL",
    )
    ollama_api_key: str = Field(
        default="ollama",
        validation_alias="HEARTH_OLLAMA_API_KEY",
        description="Placeholder key required by the OpenAI client; Ollama ignores it.",
    )

    # Local data (SQLite memory) — no network ports opened by the daemon itself
    data_dir: Path = Field(
        default=Path("data"),
        validation_alias="HEARTH_DATA_DIR",
        description="Directory for SQLite memory and other local state.",
    )

    log_level: str = Field(default="INFO", validation_alias="HEARTH_LOG_LEVEL")

    # M3 — core tools (least-privilege defaults)
    file_search_roots: list[Path] = Field(
        default_factory=list,
        validation_alias="HEARTH_FILE_SEARCH_ROOTS",
        description="Optional comma-separated roots for file search; empty = platform default.",
    )
    web_research_enabled: bool = Field(
        default=True,
        validation_alias="HEARTH_WEB_RESEARCH_ENABLED",
    )
    web_research_max_bytes: int = Field(
        default=512_000,
        validation_alias="HEARTH_WEB_RESEARCH_MAX_BYTES",
    )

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


class MissingConfigError(RuntimeError):
    """Raised when required configuration is absent."""
