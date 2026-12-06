"""HEA-206: tests must never run the real launchctl (it kills the live test daemons)."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from hearth_daemon import roundtrip_daemon
from hearth_daemon import telegram_roundtrip
from hearth_daemon.telegram_roundtrip import FileCredentialStore
from hearth_daemon.telegram_roundtrip import Keychain
from hearth_daemon.telegram_roundtrip import MergedCredentialStore


def _pretend_mac_with_launchctl(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Make _launchctl_available() true on any CI OS and record (never run) launchctl calls."""
    calls: list[object] = []
    monkeypatch.setattr(roundtrip_daemon.sys, "platform", "darwin")
    monkeypatch.setattr(roundtrip_daemon.shutil, "which", lambda _name: "/bin/launchctl")

    real_run = subprocess.run

    def spy_run(args: object, *a: object, **kw: object) -> subprocess.CompletedProcess[str]:
        if isinstance(args, (list, tuple)) and args and Path(str(args[0])).name == "launchctl":
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        return real_run(args, *a, **kw)  # type: ignore[call-overload]

    monkeypatch.setattr(roundtrip_daemon.subprocess, "run", spy_run)
    return calls


@pytest.mark.real_roundtrip_prepare
def test_real_prepare_roundtrip_target_honors_env_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _pretend_mac_with_launchctl(monkeypatch)
    monkeypatch.setenv("HEARTH_ROUNDTRIP_NO_LAUNCHCTL", "1")
    roundtrip_daemon.prepare_roundtrip_target("nb")
    assert calls == []


@pytest.mark.real_roundtrip_prepare
def test_real_prepare_would_call_launchctl_without_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Proves the spy works: without the guard the real body issues bootout + kickstart."""
    calls = _pretend_mac_with_launchctl(monkeypatch)
    monkeypatch.delenv("HEARTH_ROUNDTRIP_NO_LAUNCHCTL", raising=False)
    roundtrip_daemon.prepare_roundtrip_target("nb")
    assert len(calls) == 2  # bootout peer + kickstart -k active


@pytest.mark.real_roundtrip_prepare
def test_roundtrip_run_cli_does_not_call_launchctl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The `run` CLI path (unmocked prepare) with an isolated, empty credential store."""
    calls = _pretend_mac_with_launchctl(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    store = MergedCredentialStore(
        FileCredentialStore(tmp_path / "state"),
        Keychain(runner=lambda args: subprocess.CompletedProcess(args, 1, "", "")),
    )
    code = telegram_roundtrip.execute(
        ["run", "--cases", "smoke", "--repeats", "1", "--pause", "0",
         "--bot", "@hearth_test_davidsods_bot", "--report", str(tmp_path / "report.json")],
        credential_store=store,
    )
    capsys.readouterr()
    assert code == telegram_roundtrip.EXIT_NO_SESSION
    assert calls == []


@pytest.mark.parametrize(
    "command,kwargs",
    [
        (["launchctl", "version"], {}),
        (["/bin/launchctl", "list"], {}),
        ("launchctl bootout gui/501/com.example", {"shell": True}),
        (["sh", "-c", "launchctl kickstart -k gui/501/com.example"], {}),
    ],
)
def test_session_guard_blocks_real_launchctl(
    command: object,
    kwargs: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    launchctl_violations: list[str],
) -> None:
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: "/bin/launchctl" if name == "launchctl" else None)
    before = len(launchctl_violations)
    with pytest.raises(AssertionError, match="real launchctl"):
        subprocess.run(command, check=False, **kwargs)  # type: ignore[call-overload]
    assert len(launchctl_violations) == before + 1


def test_session_guard_allows_a_fake_launchctl_on_path(tmp_path: Path) -> None:
    fake = tmp_path / "launchctl"
    fake.write_text("#!/bin/sh\necho fake\n", encoding="utf-8")
    fake.chmod(0o755)
    out = subprocess.run([str(fake)], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "fake"
