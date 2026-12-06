"""Global safety rails for tests that run on a developer Mac."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Callable

import pytest


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "real_roundtrip_prepare: exercise roundtrip_daemon helpers without their test no-ops",
    )


def _is_real_launchctl(command: object) -> bool:
    if isinstance(command, (str, bytes, os.PathLike)):
        executable = os.fsdecode(command)
    elif isinstance(command, (list, tuple)) and command:
        executable = os.fsdecode(command[0])
    else:
        return False
    if Path(executable).name != "launchctl":
        return False
    resolved = shutil.which(executable) if not os.path.isabs(executable) else executable
    return resolved is not None and Path(resolved).resolve() == Path("/bin/launchctl").resolve()


def _guard_launchctl(call: Callable[..., Any]) -> Callable[..., Any]:
    def guarded(*args: Any, **kwargs: Any) -> Any:
        command = args[0] if args else kwargs.get("args")
        if _is_real_launchctl(command):
            raise AssertionError("tests must not call real launchctl")
        return call(*args, **kwargs)

    return guarded


@pytest.fixture(scope="session", autouse=True)
def _prevent_real_launchctl() -> None:
    """Keep the whole test session from changing developer LaunchAgent state."""
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("HEARTH_ROUNDTRIP_NO_LAUNCHCTL", "1")
    for name in ("run", "Popen", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, _guard_launchctl(getattr(subprocess, name)))
    yield
    monkeypatch.undo()


@pytest.fixture(autouse=True)
def _disable_roundtrip_prepare(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Disable round-trip daemon management except in direct helper tests."""

    if request.node.get_closest_marker("real_roundtrip_prepare"):
        return

    from hearth_daemon import roundtrip_daemon
    from hearth_daemon import telegram_roundtrip

    monkeypatch.setattr(roundtrip_daemon, "prepare_roundtrip_target", lambda _target: None)
    monkeypatch.setattr(roundtrip_daemon, "_launchctl_available", lambda: False)
    # telegram_roundtrip imports this helper directly, so patch its binding too.
    monkeypatch.setattr(telegram_roundtrip, "prepare_roundtrip_target", lambda _target: None)
