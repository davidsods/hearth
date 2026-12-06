"""Regression coverage for round-trip test isolation on macOS."""

from __future__ import annotations

from pathlib import Path
import subprocess

from hearth_daemon import telegram_roundtrip


def test_roundtrip_main_does_not_execute_launchctl(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """The CLI must be safe even when a Mac has launchctl available."""
    calls: list[object] = []

    def spy(call):
        def wrapped(*args, **kwargs):
            command = args[0] if args else kwargs.get("args")
            calls.append(command)
            if call == "run":
                return subprocess.CompletedProcess(command, 0, "", "")
            if call == "Popen":
                return object()
            if call == "check_call":
                return 0
            return b""

        return wrapped

    for name in ("run", "Popen", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, spy(name))

    code = telegram_roundtrip.main(
        ["run", "--cases", "smoke", "--report", str(tmp_path / "report.json")]
    )

    assert code == telegram_roundtrip.EXIT_NO_SESSION
    assert not any(
        isinstance(command, (list, tuple))
        and command
        and Path(command[0]).name == "launchctl"
        for command in calls
    )
    capsys.readouterr()
