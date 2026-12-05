"""HEA-129/161 egress audit hook and process sampler (hermetic)."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hearth_daemon.egress import (
    maybe_install_egress_logger,
    stop_egress_sampler,
    summarize,
)


@pytest.fixture(autouse=True)
def _reset_egress_module(monkeypatch: pytest.MonkeyPatch) -> None:
    import hearth_daemon.egress as egress

    stop_egress_sampler()
    monkeypatch.setattr(egress, "_hook_installed", False, raising=False)
    monkeypatch.setattr(egress, "_log_path", None, raising=False)
    monkeypatch.setattr(egress, "_hostname_lookups", set(), raising=False)
    monkeypatch.setattr(egress, "_sampler_enabled", False, raising=False)
    monkeypatch.delenv("HEARTH_EGRESS_LOG", raising=False)
    monkeypatch.delenv("HEARTH_EGRESS_SAMPLER_INTERVAL", raising=False)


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


def test_sampler_records_subprocess_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    curl = shutil.which("curl")
    if curl is None:
        pytest.skip("curl not installed")

    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    monkeypatch.setenv("HEARTH_EGRESS_SAMPLER_INTERVAL", "0.15")
    assert maybe_install_egress_logger() is True

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    port = server.getsockname()[1]
    server.listen(5)
    try:
        proc = subprocess.Popen(
            [curl, "-sS", "--max-time", "2", f"http://127.0.0.1:{port}/"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            if log.is_file():
                text = log.read_text(encoding="utf-8")
                if f"127.0.0.1:{port}" in text and '"source":"sampler"' in text:
                    break
            time.sleep(0.05)
        proc.wait(timeout=5)
    finally:
        server.close()
        stop_egress_sampler()

    assert log.is_file()
    rows = [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    sampler_hits = [
        row
        for row in rows
        if row.get("source") == "sampler" and row.get("port") == port
    ]
    assert sampler_hits, "expected sampler to log curl's TCP connection"