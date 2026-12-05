"""HEA-129 egress audit hook (stdlib, hermetic)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from hearth_daemon.egress import maybe_install_egress_logger, summarize


@pytest.fixture(autouse=True)
def _reset_egress_module(monkeypatch: pytest.MonkeyPatch) -> None:
    import hearth_daemon.egress as egress

    monkeypatch.setattr(egress, "_hook_installed", False, raising=False)
    monkeypatch.setattr(egress, "_log_path", None, raising=False)
    monkeypatch.setattr(egress, "_hostname_lookups", set(), raising=False)
    monkeypatch.delenv("HEARTH_EGRESS_LOG", raising=False)


def test_hook_off_when_env_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_EGRESS_LOG", raising=False)
    log = tmp_path / "egress.jsonl"
    assert maybe_install_egress_logger() is False
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.listen(1)
        client = socket.socket()
        client.connect(("127.0.0.1", port))
        client.close()
    finally:
        s.close()
    assert not log.is_file()


def test_local_connect_logged_and_summarized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    assert maybe_install_egress_logger() is True

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    port = server.getsockname()[1]
    server.listen(1)
    try:
        client = socket.socket()
        client.connect(("127.0.0.1", port))
        client.close()
    finally:
        server.close()

    assert log.is_file()
    text = log.read_text(encoding="utf-8")
    assert "127.0.0.1" in text
    assert "hearth-eval-secret" not in text

    assert summarize(log) == 1

    ollama_log = tmp_path / "ollama.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(ollama_log))
    import hearth_daemon.egress as egress

    monkeypatch.setattr(egress, "_hook_installed", False, raising=False)
    monkeypatch.setattr(egress, "_log_path", None, raising=False)
    maybe_install_egress_logger()
    sock = socket.socket()
    try:
        sock.connect(("127.0.0.1", 11434))
    except OSError:
        pass
    sock.close()
    assert summarize(ollama_log) == 0


def test_cli_summarize_module(tmp_path: Path) -> None:
    log = tmp_path / "bad.jsonl"
    log.write_text(
        '{"host":"example.com","port":443,"resolved":"example.com","pid":1}\n',
        encoding="utf-8",
    )
    repo = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(repo / "src")}
    proc = subprocess.run(
        [sys.executable, "-m", "hearth_daemon.egress", "summarize", str(log)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "example.com:443" in proc.stdout
    assert "unexpected" in proc.stdout