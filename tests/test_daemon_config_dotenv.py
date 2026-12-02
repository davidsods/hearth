"""Settings loaded from a cwd `.env` file (same as LaunchAgent WorkingDirectory)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic_settings.exceptions import SettingsError

from hearth_daemon.config import Settings


def _write_dotenv(tmp_path: Path, body: str) -> Path:
    work = tmp_path / "app_support"
    work.mkdir()
    (work / ".env").write_text(body, encoding="utf-8")
    return work


def test_dotenv_empty_telegram_chat_ids_parsed_as_empty_list(tmp_path: Path) -> None:
    """Pre-NoDecode fix: empty value raised SettingsError (JSON decode on '')."""
    work = _write_dotenv(
        tmp_path,
        "\n".join(
            [
                "HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=",
                "HEARTH_TELEGRAM_ALLOW_UNRESTRICTED=true",
                "HEARTH_CHANNEL_TELEGRAM_ENABLED=true",
                "HEARTH_TELEGRAM_BOT_TOKEN=123:unittest",
            ]
        )
        + "\n",
    )
    cwd = os.getcwd()
    try:
        os.chdir(work)
        settings = Settings()
    finally:
        os.chdir(cwd)
    assert settings.telegram_allowed_chat_ids == []
    assert settings.telegram_allow_unrestricted is True
    assert settings.telegram_chat_allowed(999_001) is True


def test_dotenv_single_telegram_chat_id(tmp_path: Path) -> None:
    work = _write_dotenv(
        tmp_path,
        "HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=123\nHEARTH_TELEGRAM_BOT_TOKEN=123:unittest\n",
    )
    cwd = os.getcwd()
    try:
        os.chdir(work)
        settings = Settings()
    finally:
        os.chdir(cwd)
    assert settings.telegram_allowed_chat_ids == [123]


def test_dotenv_comma_separated_telegram_chat_ids(tmp_path: Path) -> None:
    work = _write_dotenv(
        tmp_path,
        "HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=1,2\nHEARTH_TELEGRAM_BOT_TOKEN=123:unittest\n",
    )
    cwd = os.getcwd()
    try:
        os.chdir(work)
        settings = Settings()
    finally:
        os.chdir(cwd)
    assert settings.telegram_allowed_chat_ids == [1, 2]


def test_dotenv_empty_comma_split_list_fields(tmp_path: Path) -> None:
    work = _write_dotenv(
        tmp_path,
        "\n".join(
            [
                "HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=",
                "HEARTH_FILE_SEARCH_ROOTS=",
                "HEARTH_IMESSAGE_ALLOWED_HANDLES=",
                "HEARTH_WHATSAPP_ALLOWED_SENDERS=",
                "HEARTH_TELEGRAM_BOT_TOKEN=123:unittest",
            ]
        )
        + "\n",
    )
    cwd = os.getcwd()
    try:
        os.chdir(work)
        settings = Settings()
    finally:
        os.chdir(cwd)
    assert settings.telegram_allowed_chat_ids == []
    assert settings.file_search_roots == []
    assert settings.imessage_allowed_handles == []
    assert settings.whatsapp_allowed_senders == []


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("", []),
        ("123", [123]),
        ("1,2", [1, 2]),
    ],
)
def test_dotenv_telegram_chat_ids_table(tmp_path: Path, raw: str, expected: list[int]) -> None:
    work = _write_dotenv(
        tmp_path,
        f"HEARTH_TELEGRAM_ALLOWED_CHAT_IDS={raw}\nHEARTH_TELEGRAM_BOT_TOKEN=123:unittest\n",
    )
    cwd = os.getcwd()
    try:
        os.chdir(work)
        settings = Settings()
    finally:
        os.chdir(cwd)
    assert settings.telegram_allowed_chat_ids == expected


def test_settings_error_reproduced_when_json_decode_not_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Documents failure mode: pydantic-settings JSON-decodes list fields before validators."""

    from pydantic import Field, field_validator
    from pydantic_settings import BaseSettings, SettingsConfigDict

    class BrokenSettings(BaseSettings):
        model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
        telegram_allowed_chat_ids: list[int] = Field(
            default_factory=list,
            validation_alias="HEARTH_TELEGRAM_ALLOWED_CHAT_IDS",
        )

        @field_validator("telegram_allowed_chat_ids", mode="before")
        @classmethod
        def _parse(cls, value: object) -> object:
            if value is None or value == "":
                return []
            return value

    import tempfile

    with tempfile.TemporaryDirectory() as td:
        Path(td, ".env").write_text("HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=\n", encoding="utf-8")
        cwd = os.getcwd()
        try:
            os.chdir(td)
            with pytest.raises(SettingsError, match="telegram_allowed_chat_ids"):
                BrokenSettings()
        finally:
            os.chdir(cwd)