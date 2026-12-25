"""Typed hearth-nb configuration loaded once from the process environment.

Feature flags live in ``hearth_nb.flags``; this module holds non-flag settings and
secrets. Direct ``os.environ`` / ``os.getenv`` reads outside this module and
``flags.py`` are being migrated (see ``scripts/ci-check-nb-environ-reads.py``).
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from pydantic import Field, SecretStr, field_serializer
from pydantic_settings import BaseSettings, SettingsConfigDict

from hearth_nb.ollama_keep_alive import DEFAULT_KEEP_ALIVE

SIGNED_IN_PROFILE_NAME = ".hearth-browser-profile"


class NbSettings(BaseSettings):
    """Runtime settings for hearth-nb (process environment only)."""

    model_config = SettingsConfigDict(
        extra="ignore",
        populate_by_name=True,
    )

    _SECRET_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "ollama_api_key",
            "tavily_api_key",
            "telegram_bot_token",
            "test_bot_token",
            "test_daemon_bot_token",
        }
    )

    data_dir: Path = Field(
        default=Path("data"),
        validation_alias="HEARTH_DATA_DIR",
    )
    hearth_db: str = Field(
        default="",
        validation_alias="HEARTH_HEARTH_DB",
        description="Optional absolute path override for unified hearth.db.",
    )
    file_search_roots: str = Field(default="", validation_alias="HEARTH_FILE_SEARCH_ROOTS")
    log_level: str = Field(
        default="INFO",
        validation_alias="HEARTH_LOG_LEVEL",
    )
    user_timezone: str = Field(
        default="America/Los_Angeles",
        validation_alias="HEARTH_USER_TIMEZONE",
    )
    launch_agent_label: str = Field(
        default="",
        validation_alias="HEARTH_LAUNCH_AGENT_LABEL",
    )
    install_ram_gb: str = Field(
        default="",
        validation_alias="HEARTH_INSTALL_RAM_GB",
    )
    ollama_base_url: str = Field(
        default="",
        validation_alias="HEARTH_OLLAMA_BASE_URL",
    )
    ollama_api_key: SecretStr = Field(
        default=SecretStr("ollama"),
        validation_alias="HEARTH_OLLAMA_API_KEY",
    )
    ollama_keep_alive: str = Field(
        default=DEFAULT_KEEP_ALIVE,
        validation_alias="HEARTH_OLLAMA_KEEP_ALIVE",
    )
    mcp_config_path: str = Field(
        default="",
        validation_alias="HEARTH_MCP_CONFIG_PATH",
    )
    whisper_cli: str = Field(
        default="",
        validation_alias="HEARTH_NB_WHISPER_CLI",
    )
    whisper_model: str = Field(
        default="",
        validation_alias="HEARTH_NB_WHISPER_MODEL",
    )
    tavily_api_key: SecretStr | None = Field(
        default=None,
        validation_alias="HEARTH_TAVILY_API_KEY",
    )
    telegram_bot_token: SecretStr | None = Field(
        default=None,
        validation_alias="HEARTH_TELEGRAM_BOT_TOKEN",
    )
    test_bot_token: SecretStr | None = Field(
        default=None,
        validation_alias="HEARTH_TEST_BOT_TOKEN",
    )
    test_daemon_bot_token: SecretStr | None = Field(
        default=None,
        validation_alias="HEARTH_NB_TEST_BOT_TOKEN",
    )
    egress_permit_span_ttl_sec: float = Field(
        default=120.0,
        validation_alias="HEARTH_NB_EGRESS_PERMIT_SPAN_TTL_SEC",
        description="Proxy permit span TTL when close IPC fails (seconds).",
    )

    @field_serializer("data_dir")
    def _serialize_path(self, value: Path) -> str:
        return str(value)

    def safe_dict(self) -> dict[str, Any]:
        """JSON-friendly dump with secrets redacted."""
        return self.model_dump(
            mode="json",
            exclude=self._SECRET_FIELDS,
        )

    def __repr__(self) -> str:
        return f"NbSettings({self.safe_dict()!r})"

    def __str__(self) -> str:
        return repr(self)


@lru_cache(maxsize=1)
def get_settings() -> NbSettings:
    """Load and cache settings for the process."""
    return NbSettings()


def playwright_debugging_enabled() -> bool:
    return any(key in os.environ for key in ("DEBUG", "DEBUGP", "PWDEBUG", "NODE_DEBUG"))


def browser_sign_in_environment() -> dict[str, str]:
    """Pass only basic OS configuration to the standalone Chromium process."""
    return {key: os.environ[key] for key in ("HOME", "PATH", "TMPDIR", "LANG") if key in os.environ}


def reload_settings() -> NbSettings:
    """Clear cached settings (tests) and reload from the environment."""
    from hearth_nb import flags as flag_module

    get_settings.cache_clear()
    flag_module.clear_flag_value_cache()
    return get_settings()
