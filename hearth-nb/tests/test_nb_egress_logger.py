"""HEARTH_EGRESS_LOG for nb entrypoints (hearth_nb.egress_logger, HEA-163)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from hearth_nb.egress import maybe_install_egress_logger, stop_egress_sampler, summarize
from hearth_nb.egress_policy import user_egress_tool

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _reset_egress_module(monkeypatch: pytest.MonkeyPatch) -> None:
    import hearth_nb.egress_logger as egress

    stop_egress_sampler()
    monkeypatch.setattr(egress, "_hook_installed", False, raising=False)
    monkeypatch.setattr(egress, "_log_path", None, raising=False)
    monkeypatch.setattr(egress, "_hostname_lookups", set(), raising=False)
    monkeypatch.setattr(egress, "_sampler_enabled", False, raising=False)
    monkeypatch.delenv("HEARTH_EGRESS_LOG", raising=False)
    monkeypatch.delenv("HEARTH_EGRESS_SAMPLER_INTERVAL", raising=False)


def test_nb_summarize_fails_on_outside_connect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    assert maybe_install_egress_logger() is True

    sock = socket.socket()
    try:
        sock.connect(("93.184.216.34", 80))
    except OSError:
        pytest.skip("cannot reach planted outside host from CI")
    sock.close()

    assert summarize(log) == 1

    env = {
        **os.environ,
        "PYTHONPATH": f"{REPO / 'src'}:{REPO / 'hearth-nb' / 'src'}",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "hearth_nb.egress", "summarize", str(log)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "EGRESS_FAIL" in (proc.stdout or "") + (proc.stderr or "")


def test_audit_hook_records_tool_call_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    assert maybe_install_egress_logger() is True

    sock = socket.socket()
    try:
        with user_egress_tool(
            "search_web",
            declared_hosts=("duckduckgo.com", "93.184.216.34", "example.com"),
        ):
            try:
                sock.connect(("93.184.216.34", 80))
            except OSError:
                pytest.skip("cannot reach planted outside host from CI")
    finally:
        sock.close()

    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    tool_rows = [r for r in rows if r.get("kind") == "tool"]
    connect_rows = [r for r in rows if r.get("kind") != "tool"]
    assert tool_rows[0]["tool_call_id"] == tool_rows[1]["tool_call_id"]
    assert connect_rows[0].get("tool_call_id") == tool_rows[0]["tool_call_id"]
    assert connect_rows[0].get("engine") == "nb"
    assert summarize(log) == 0


def test_planted_log_line_fails_summarize(tmp_path: Path) -> None:
    log = tmp_path / "bad.jsonl"
    log.write_text(
        '{"host":"example.com","port":443,"resolved":"example.com","pid":1}\n',
        encoding="utf-8",
    )
    assert summarize(log) == 1
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["host"] == "example.com"


def test_lsof_parser_records_local_endpoint_and_device() -> None:
    from hearth_nb.egress_logger import _parse_lsof_output

    output = (
        "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
        "Python 4242 user 12u IPv4 0xabc123 0t0 TCP 192.0.2.10:49152->198.51.100.20:443 (ESTABLISHED)\n"
    )
    assert _parse_lsof_output(output) == [
        ("198.51.100.20", 443, 4242, "192.0.2.10:49152", "0xabc123")
    ]


def test_lsof_parser_bracketed_ipv6_loopback() -> None:
    from hearth_nb.egress_logger import _parse_lsof_output

    output = (
        "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
        "Python 4242 user 13u IPv6 0xdef456 0t0 TCP [::1]:50000->[::1]:11434 (ESTABLISHED)\n"
    )
    assert _parse_lsof_output(output) == [("::1", 11434, 4242, "[::1]:50000", "0xdef456")]


def test_lsof_parser_keeps_row_when_local_endpoint_unparsable() -> None:
    from hearth_nb.egress_logger import _parse_lsof_output

    output = (
        "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
        "Python 4242 user 14u IPv4 0x1 0t0 TCP *->198.51.100.20:443 (ESTABLISHED)\n"
    )
    assert _parse_lsof_output(output) == [("198.51.100.20", 443, 4242, None, "0x1")]
