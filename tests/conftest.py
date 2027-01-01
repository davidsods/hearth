"""Global safety rails for tests that run on a developer Mac (HEA-206)."""

from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from typing import Any, Iterator

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_NB_SRC = _REPO_ROOT / "hearth-nb" / "src"
_NB_DEV_SRC = _REPO_ROOT / "hearth-nb-dev" / "src"

# Match hearth-nb/tests/conftest.py when workspace tests run on their own.
# hearth-nb-dev also ships a hearth_nb.eval shim, so the runtime source comes first.
for _source in (_NB_DEV_SRC, _NB_SRC):
    if _source.is_dir() and str(_source) not in sys.path:
        sys.path.insert(0, str(_source))

_REAL_LAUNCHCTL = Path("/bin/launchctl")
_ORIG_POPEN = subprocess.Popen
_LAUNCHCTL_VIOLATIONS: list[str] = []


def _register_hearth_nb_schema_evaluators() -> None:
    nb_str = str(_NB_SRC.resolve())
    inserted = False
    if _NB_SRC.is_dir() and nb_str not in sys.path:
        sys.path.insert(0, nb_str)
        inserted = True
    try:
        from hearth_nb.eval.schema_evaluators import register_hearth_nb_schema_evaluators

        register_hearth_nb_schema_evaluators()
    except ImportError:
        pass
    finally:
        for name in list(sys.modules):
            if name == "hearth_nb" or name.startswith("hearth_nb."):
                del sys.modules[name]
        if inserted:
            sys.path.remove(nb_str)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "real_roundtrip_prepare: exercise roundtrip_daemon helpers without their test no-ops",
    )
    _register_hearth_nb_schema_evaluators()


def _command_tokens(command: object) -> list[str]:
    """Every word a command could execute, including shell strings and `sh -c` bodies."""
    if isinstance(command, (str, bytes, os.PathLike)):
        words = [os.fsdecode(command)]
    elif isinstance(command, (list, tuple)):
        words = [os.fsdecode(w) for w in command if isinstance(w, (str, bytes, os.PathLike))]
    else:
        return []
    tokens: list[str] = []
    for word in words:
        try:
            tokens.extend(shlex.split(word))
        except ValueError:
            tokens.extend(word.split())
    return tokens


def _is_real_launchctl_token(token: str) -> bool:
    if Path(token).name != "launchctl":
        return False
    resolved = token if os.path.isabs(token) else shutil.which(token)
    return resolved is not None and Path(resolved).resolve() == _REAL_LAUNCHCTL.resolve()


def _check_command(command: object) -> None:
    if any(_is_real_launchctl_token(tok) for tok in _command_tokens(command)):
        _LAUNCHCTL_VIOLATIONS.append(repr(command))
        raise AssertionError(f"tests must not call real launchctl: {command!r}")


class _GuardedPopen(_ORIG_POPEN):  # type: ignore[misc, valid-type]
    """subprocess.run/call/check_call/check_output all construct Popen, so this covers them."""

    def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
        _check_command(args)
        super().__init__(args, *rest, **kwargs)


@pytest.fixture(scope="session", autouse=True)
def _prevent_real_launchctl() -> Iterator[None]:
    """Keep the whole test session from changing developer LaunchAgent state."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HEARTH_ROUNDTRIP_NO_LAUNCHCTL", "1")
        mp.setattr(subprocess, "Popen", _GuardedPopen)
        yield
    if _LAUNCHCTL_VIOLATIONS:
        pytest.fail(
            "tests called real launchctl (possibly swallowed by an except): "
            + "; ".join(_LAUNCHCTL_VIOLATIONS)
        )


@pytest.fixture
def launchctl_violations() -> Iterator[list[str]]:
    """For tests that deliberately trip the guard: lets them assert, then clear, violations."""
    start = len(_LAUNCHCTL_VIOLATIONS)
    yield _LAUNCHCTL_VIOLATIONS
    del _LAUNCHCTL_VIOLATIONS[start:]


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
