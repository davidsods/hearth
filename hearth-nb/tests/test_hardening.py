"""P1 gates: import guard, fail-closed Ollama URL, hardened nanobot config."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from hearth_nb.app import (
    assert_hearth_nb_import_guard,
    bootstrap_hearth_nb,
    build_config,
    load_settings,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_IMPORT_GUARD_SNIPPET = """
from hearth_nb.app import bootstrap_hearth_nb

bootstrap_hearth_nb()

import sys

forbidden_prefixes = (
    "nanobot.webui",
    "nanobot.update_",
    "nanobot.release_feed",
    "nanobot.gateway",
)
blocked = sorted(
    name
    for name in sys.modules
    if name == "langfuse"
    or any(name.startswith(prefix) for prefix in forbidden_prefixes)
)
if blocked:
    raise SystemExit("blocked modules: " + ", ".join(blocked))
"""


def _run_import_guard_child(data_dir: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["HEARTH_OLLAMA_BASE_URL"] = "http://127.0.0.1:11434/v1"
    env["HEARTH_DATA_DIR"] = str(data_dir)
    env["PYTHONPATH"] = str(_REPO_ROOT / "hearth-nb" / "src")
    return subprocess.run(
        [sys.executable, "-c", _IMPORT_GUARD_SNIPPET],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_import_guard_no_blocked_modules_in_subprocess(tmp_path: Path) -> None:
    result = _run_import_guard_child(tmp_path)
    assert result.returncode == 0, result.stderr or result.stdout


def test_import_guard_raises_when_blocked_module_present() -> None:
    import sys

    sys.modules["nanobot.webui"] = object()  # type: ignore[assignment]
    try:
        with pytest.raises(RuntimeError, match="blocked modules"):
            assert_hearth_nb_import_guard()
    finally:
        sys.modules.pop("nanobot.webui", None)


def test_missing_ollama_base_url_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("HEARTH_OLLAMA_BASE_URL", raising=False)
    with pytest.raises(ValueError, match="HEARTH_OLLAMA_BASE_URL"):
        load_settings()


def test_build_config_pins_loopback_ollama_and_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    settings = load_settings()
    config = build_config(settings)

    assert config.tools.restrict_to_workspace is True
    assert config.tools.web.enable is False
    assert config.tools.exec.enable is False
    assert config.tools.webui_allow_local_service_access is False
    assert config.tools.webui_allow_remote_package_install is False
    assert config.transcription.enabled is False
    assert config.gateway.heartbeat.enabled is False
    assert config.agents.defaults.max_concurrent_subagents == 1
    assert config.agents.defaults.dream.enabled is False
    assert str(config.providers.ollama.api_base) == "http://127.0.0.1:11434/v1"

    matched_base = config.get_api_base(model=settings.ollama_model)
    assert matched_base == "http://127.0.0.1:11434/v1"
    assert "openai.com" not in (matched_base or "")


def test_bootstrap_hearth_nb_runs_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    settings, config = bootstrap_hearth_nb()
    assert settings.ollama_base_url.startswith("http://127.0.0.1")
    assert config.providers.ollama.api_base