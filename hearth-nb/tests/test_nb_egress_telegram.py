"""Telegram channel egress attribution (HEA-168 / HEA-168b)."""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import types
from pathlib import Path

import pytest

from hearth_nb.egress import maybe_install_egress_logger, stop_egress_sampler, summarize
from hearth_nb.egress_hosts import TELEGRAM_API_HOSTS
from hearth_nb.egress_logger import clear_egress_audit_session
from hearth_nb.egress_policy import (
    egress_caller_context,
    log_channel_phase,
    module_indicates_telegram_egress_caller,
)

_TELEGRAM_IP = "149.154.166.110"
_TELEGRAM_PORT = 443
_TS = "2026-12-05T12:00:01Z"
_START_TS = "2026-12-05T12:00:00Z"
_END_TS = "2026-12-05T12:00:05Z"
_PID = 44001
_CALL_ID = "tg-call"


@pytest.fixture(autouse=True)
def _reset_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    import hearth_nb.egress_logger as egress

    stop_egress_sampler()
    monkeypatch.setattr(egress, "_hook_installed", False, raising=False)
    monkeypatch.setattr(egress, "_log_path", None, raising=False)
    monkeypatch.setattr(egress, "_hostname_lookups", set(), raising=False)
    monkeypatch.setattr(egress, "_sampler_enabled", False, raising=False)
    monkeypatch.delenv("HEARTH_EGRESS_LOG", raising=False)
    yield
    stop_egress_sampler()
    clear_egress_audit_session()


def _connect_line(*, caller: str | None = None, source: str = "audit-hook") -> str:
    row: dict[str, object] = {
        "ts": _TS,
        "host": _TELEGRAM_IP,
        "port": _TELEGRAM_PORT,
        "resolved": _TELEGRAM_IP,
        "pid": _PID,
        "source": source,
    }
    if caller is not None:
        row["caller"] = caller
    return json.dumps(row)


def _channel_span(phase: str, *, egress_resolved_ips: list[str]) -> str:
    row: dict[str, object] = {
        "kind": "channel",
        "phase": phase,
        "channel": "telegram",
        "tool_call_id": _CALL_ID,
        "pid": _PID,
        "ts": _START_TS if phase == "start" else _END_TS,
        "egress_hosts": ["api.telegram.org"],
        "egress_resolved_ips": egress_resolved_ips,
    }
    return json.dumps(row)


def test_telegram_send_path_connect_is_attributed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    assert maybe_install_egress_logger() is True
    log_channel_phase(
        "start",
        "telegram",
        call_id=_CALL_ID,
        pid=_PID,
        egress_hosts=("api.telegram.org",),
        egress_resolved_ips=(_TELEGRAM_IP,),
    )
    sock = socket.socket()
    try:
        with egress_caller_context("telegram"):
            try:
                sock.connect((_TELEGRAM_IP, _TELEGRAM_PORT))
            except OSError:
                pytest.skip("cannot reach planted telegram IP from CI")
    finally:
        sock.close()
    log_channel_phase("end", "telegram", call_id=_CALL_ID, pid=_PID)

    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    connect_rows = [row for row in rows if row.get("kind") not in {"tool", "channel"}]
    telegram_connects = [row for row in connect_rows if row.get("host") == _TELEGRAM_IP]
    assert telegram_connects
    assert telegram_connects[0].get("caller") == "telegram"
    assert summarize(log) == 0


def test_sampler_skips_local_resolver_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hearth_nb.egress_logger as egress_mod

    log = tmp_path / "sampler-resolver.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    assert maybe_install_egress_logger() is True
    egress_mod._log_path = log  # noqa: SLF001
    monkeypatch.setattr(
        egress_mod,
        "_connections_via_lsof",
        lambda _pids: [("127.0.0.53", 53, 999, "127.0.0.1:52000", "0x1")],
    )
    monkeypatch.setattr(egress_mod, "_connections_via_proc", lambda _pids: [])
    egress_mod._sample_once()
    assert log.read_text(encoding="utf-8") == ""


def test_local_resolver_connect_is_not_logged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    assert maybe_install_egress_logger() is True
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        try:
            sock.connect(("127.0.0.53", 53))
        except OSError:
            pytest.skip("cannot connect to the local resolver stub")
    finally:
        sock.close()
    text = log.read_text(encoding="utf-8") if log.is_file() else ""
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert rows == []


def test_channel_span_covers_telegram_ip_without_explicit_caller(tmp_path: Path) -> None:
    """httpcore/httpx IP connects during ``python -m hearth_nb telegram`` (no stack caller)."""
    log = tmp_path / "channel-ip.jsonl"
    log.write_text(
        "\n".join(
            [
                _channel_span("start", egress_resolved_ips=[_TELEGRAM_IP]),
                _connect_line(),
                _channel_span("end", egress_resolved_ips=[_TELEGRAM_IP]),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 0


def test_telegram_ip_without_caller_or_channel_span_fails(tmp_path: Path) -> None:
    log = tmp_path / "bad.jsonl"
    log.write_text(_connect_line() + "\n", encoding="utf-8")
    assert summarize(log) == 1


def test_tool_span_to_api_telegram_without_binding_fails(tmp_path: Path) -> None:
    pid = _PID
    call_id = "search-misroute"
    log = tmp_path / "tool-telegram.jsonl"
    log.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "kind": "tool",
                        "phase": "start",
                        "tool": "search_web",
                        "tool_call_id": call_id,
                        "pid": pid,
                        "ts": _START_TS,
                        "egress_hosts": ["duckduckgo.com"],
                        "egress_resolved_ips": ["1.2.3.4"],
                    }
                ),
                json.dumps(
                    {
                        "ts": _TS,
                        "host": "api.telegram.org",
                        "port": 443,
                        "resolved": "api.telegram.org",
                        "pid": pid,
                        "source": "audit-hook",
                        "tool_call_id": call_id,
                    }
                ),
                json.dumps(
                    {
                        "kind": "tool",
                        "phase": "end",
                        "tool": "search_web",
                        "tool_call_id": call_id,
                        "pid": pid,
                        "ts": _END_TS,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1


def test_open_channel_span_and_tool_pinned_ips_both_enforced(tmp_path: Path) -> None:
    """HEA-168 channel attribution + HEA-164 tool IP pins in one summarize pass."""
    pid = _PID
    tool_call = "search-pins"
    search_ip = "104.16.1.1"
    log = tmp_path / "channel-and-tool.jsonl"
    log.write_text(
        "\n".join(
            [
                _channel_span("start", egress_resolved_ips=[_TELEGRAM_IP]),
                json.dumps(
                    {
                        "kind": "tool",
                        "phase": "start",
                        "tool": "search_web",
                        "tool_call_id": tool_call,
                        "pid": pid,
                        "ts": _START_TS,
                        "egress_hosts": ["html.duckduckgo.com"],
                        "egress_resolved_ips": [search_ip],
                    }
                ),
                _connect_line(),
                json.dumps(
                    {
                        "ts": _TS,
                        "host": search_ip,
                        "port": 443,
                        "resolved": search_ip,
                        "pid": pid,
                        "source": "sampler",
                    }
                ),
                json.dumps(
                    {
                        "ts": _TS,
                        "host": "api.telegram.org",
                        "port": 443,
                        "resolved": "api.telegram.org",
                        "pid": pid,
                        "source": "audit-hook",
                        "tool_call_id": tool_call,
                    }
                ),
                json.dumps(
                    {
                        "kind": "tool",
                        "phase": "end",
                        "tool": "search_web",
                        "tool_call_id": tool_call,
                        "pid": pid,
                        "ts": _END_TS,
                    }
                ),
                _channel_span("end", egress_resolved_ips=[_TELEGRAM_IP]),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1


def test_unknown_host_still_fails(tmp_path: Path) -> None:
    log = tmp_path / "unknown.jsonl"
    log.write_text(_connect_row("evil.example", port=443) + "\n", encoding="utf-8")
    assert summarize(log) == 1


def test_sampler_telegram_ip_requires_attributed_audit_hook(tmp_path: Path) -> None:
    ok_log = tmp_path / "sampler-ok.jsonl"
    ok_log.write_text(
        "\n".join(
            [
                _channel_span("start", egress_resolved_ips=[_TELEGRAM_IP]),
                _connect_line(caller="telegram"),
                _connect_line(source="sampler"),
                _channel_span("end", egress_resolved_ips=[_TELEGRAM_IP]),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(ok_log) == 0

    span_only_log = tmp_path / "sampler-channel.jsonl"
    span_only_log.write_text(
        "\n".join(
            [
                _channel_span("start", egress_resolved_ips=[_TELEGRAM_IP]),
                _connect_line(source="sampler"),
                _channel_span("end", egress_resolved_ips=[_TELEGRAM_IP]),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(span_only_log) == 0

    bad_log = tmp_path / "sampler-bad.jsonl"
    bad_log.write_text(_connect_line(source="sampler") + "\n", encoding="utf-8")
    assert summarize(bad_log) == 1


def _connect_row(
    host: str,
    *,
    port: int = 443,
    caller: str | None = None,
    source: str = "audit-hook",
    ts: str = _TS,
) -> str:
    row: dict[str, object] = {
        "ts": ts,
        "host": host,
        "port": port,
        "resolved": host,
        "pid": _PID,
        "source": source,
    }
    if caller is not None:
        row["caller"] = caller
    return json.dumps(row)


def test_explicit_telegram_caller_connect_non_api_host_fails_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = tmp_path / "explicit-live-non-api.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    assert maybe_install_egress_logger() is True
    sock = socket.socket()
    try:
        with egress_caller_context("telegram"):
            try:
                asyncio.run(asyncio.to_thread(sock.connect, ("example.com", 443)))
            except OSError:
                pass
    finally:
        sock.close()
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    connect_rows = [row for row in rows if row.get("kind") not in {"tool", "channel"}]
    assert connect_rows
    assert connect_rows[0].get("caller") == "telegram"
    assert summarize(log) == 1


def test_telegram_caller_to_non_api_host_without_channel_span_fails(tmp_path: Path) -> None:
    log = tmp_path / "explicit-non-api.jsonl"
    log.write_text(
        "\n".join(
            [
                _connect_row("example.com", caller="telegram"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1


def test_telegram_channel_span_declared_hosts_are_api_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = tmp_path / "channel-hosts.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    log_channel_phase(
        "start",
        "telegram",
        call_id=_CALL_ID,
        pid=_PID,
        egress_hosts=TELEGRAM_API_HOSTS,
    )
    row = json.loads(log.read_text(encoding="utf-8").strip())
    hosts = frozenset(row.get("egress_hosts") or [])
    assert hosts
    assert hosts <= TELEGRAM_API_HOSTS


def _connect_exec_in_module(module_name: str, host: str, port: int) -> None:
    mod = types.ModuleType(module_name)
    mod.__name__ = module_name
    sys.modules[module_name] = mod
    exec(
        "def _run(sock, dest):\n"
        "    try:\n"
        "        sock.connect(dest)\n"
        "    except OSError:\n"
        "        pass\n",
        mod.__dict__,
    )
    sock = socket.socket()
    try:
        mod._run(sock, (host, port))
    finally:
        sock.close()


@pytest.mark.parametrize(
    ("module_name", "expected"),
    [
        ("telegram", True),
        ("telegram.ext._application", True),
        ("hearth_nb.channels.telegram", True),
        ("nanobot.channels.telegram.handlers", True),
        ("telegram_foo", False),
        ("telegramx", False),
        ("hearth_nb.telegramish", False),
    ],
)
def test_module_indicates_telegram_egress_caller_boundary(
    module_name: str,
    expected: bool,
) -> None:
    assert module_indicates_telegram_egress_caller(module_name) is expected


def test_stack_inferred_telegram_connect_non_api_host_fails_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-Telegram API hosts must not get stack-inferred ``caller=telegram`` (HEA-168b)."""
    log = tmp_path / "stack-non-api.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    assert maybe_install_egress_logger() is True
    module_key = "telegram.hearth_nb_test_client"
    try:
        asyncio.run(asyncio.to_thread(_connect_exec_in_module, module_key, "example.com", 443))
    finally:
        sys.modules.pop(module_key, None)
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    connect_rows = [row for row in rows if row.get("kind") not in {"tool", "channel"}]
    assert connect_rows
    assert connect_rows[0].get("caller") is None
    assert summarize(log) == 1