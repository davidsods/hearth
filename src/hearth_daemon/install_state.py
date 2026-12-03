"""Machine-readable install snapshot written by install-dev.sh (no secrets)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

INSTALL_STATE_VERSION = 1
DEFAULT_INSTALL_STATE_REL = Path("Library/Application Support/Hearth/install-state.json")


@dataclass(frozen=True)
class InstallState:
    state_version: int
    repo_path: str
    ollama_model: str
    token_present: bool
    daemon_launchagent_installed: bool
    dev_test_install: bool
    channels: str = "telegram-only"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InstallState:
        return cls(
            state_version=int(data.get("state_version", 0)),
            repo_path=str(data.get("repo_path", "")),
            ollama_model=str(data.get("ollama_model", "")),
            token_present=bool(data.get("token_present")),
            daemon_launchagent_installed=bool(data.get("daemon_launchagent_installed")),
            dev_test_install=bool(data.get("dev_test_install", False)),
            channels=str(data.get("channels", "telegram-only")),
        )

    def validate(self) -> list[str]:
        errors: list[str] = []
        if self.state_version != INSTALL_STATE_VERSION:
            errors.append(f"state_version must be {INSTALL_STATE_VERSION}")
        if not self.repo_path:
            errors.append("repo_path empty")
        if not self.ollama_model:
            errors.append("ollama_model empty")
        return errors


def default_install_state_path(home: Path | None = None) -> Path:
    base = home or Path.home()
    return base / DEFAULT_INSTALL_STATE_REL


def read_install_state(path: Path) -> InstallState | None:
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    state = InstallState.from_dict(data)
    if state.validate():
        return None
    return state


def repo_layout_valid(repo_path: Path) -> bool:
    return (repo_path / "src" / "hearth_daemon").is_dir()


def bundled_layout_valid(root: Path) -> bool:
    return (root / "manifest.json").is_file() and (root / "wheels").is_dir()


def daemon_layout_valid(root: Path) -> bool:
    return repo_layout_valid(root) or bundled_layout_valid(root)


def telegram_masked_suffix(token: str) -> str:
    """Public status line only — never return the full token."""
    cleaned = token.strip()
    if not cleaned:
        return "Telegram not configured"
    if len(cleaned) < 4:
        return "Telegram bot connected"
    return f"Telegram bot connected (…{cleaned[-4:]})"