"""hearth-nb egress summarize policy (HEA-158 / HEA-163 / HEA-161)."""

from __future__ import annotations

import json
from pathlib import Path

from hearth_nb.egress_policy import is_model_provider_host
from hearth_nb.egress_policy import summarize


def _line(
    host: str,
    port: int,
    *,
    ts: str,
    pid: int,
    call_id: str | None = None,
    source: str = "audit-hook",
) -> str:
    row: dict[str, object] = {
        "ts": ts,
        "host": host,
        "port": port,
        "resolved": host,
        "pid": pid,
        "source": source,
    }
    if call_id is not None:
        row["tool_call_id"] = call_id
    return json.dumps(row)


def _tool(
    phase: str,
    tool: str,
    *,
    ts: str,
    pid: int,
    call_id: str,
    egress_hosts: list[str] | None = None,
) -> str:
    row: dict[str, object] = {
        "kind": "tool",
        "phase": phase,
        "tool": tool,
        "tool_call_id": call_id,
        "pid": pid,
        "ts": ts,
    }
    if phase == "start" and egress_hosts:
        row["egress_hosts"] = egress_hosts
    return json.dumps(row)


def test_attributed_search_web_passes(tmp_path: Path) -> None:
    pid = 4242
    call_id = "abc123"
    log = tmp_path / "ok.jsonl"
    log.write_text(
        "\n".join(
            [
                _tool(
                    "start",
                    "search_web",
                    ts="2026-12-05T10:00:00Z",
                    pid=pid,
                    call_id=call_id,
                    egress_hosts=["duckduckgo.com"],
                ),
                _line("duckduckgo.com", 443, ts="2026-12-05T10:00:01Z", pid=pid, call_id=call_id),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 0


def test_unattributed_outside_fails(tmp_path: Path) -> None:
    log = tmp_path / "bad.jsonl"
    log.write_text(_line("example.com", 443, ts="2026-12-05T10:00:00Z", pid=99) + "\n", encoding="utf-8")
    assert summarize(log) == 1


def test_concurrent_connect_without_call_id_fails_during_tool_window(tmp_path: Path) -> None:
    pid = 4242
    call_id = "open-call"
    log = tmp_path / "concurrent.jsonl"
    log.write_text(
        "\n".join(
            [
                _tool(
                    "start",
                    "search_web",
                    ts="2026-12-05T10:00:00Z",
                    pid=pid,
                    call_id=call_id,
                    egress_hosts=["duckduckgo.com"],
                ),
                _line("duckduckgo.com", 443, ts="2026-12-05T10:00:01Z", pid=pid, call_id=call_id),
                _line("evil.example", 443, ts="2026-12-05T10:00:01Z", pid=pid),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1


def test_sampler_primp_line_passes_with_declared_host(tmp_path: Path) -> None:
    pid = 9001
    call_id = "primp-call"
    log = tmp_path / "sampler-ok.jsonl"
    log.write_text(
        "\n".join(
            [
                _tool(
                    "start",
                    "search_web",
                    ts="2026-12-05T10:00:00Z",
                    pid=pid,
                    call_id=call_id,
                    egress_hosts=["html.duckduckgo.com"],
                ),
                _line(
                    "html.duckduckgo.com",
                    443,
                    ts="2026-12-05T10:00:01Z",
                    pid=pid,
                    source="sampler",
                ),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 0


def test_sampler_same_pid_unrelated_host_fails(tmp_path: Path) -> None:
    pid = 9002
    call_id = "open-span"
    log = tmp_path / "sampler-bad.jsonl"
    log.write_text(
        "\n".join(
            [
                _tool(
                    "start",
                    "search_web",
                    ts="2026-12-05T10:00:00Z",
                    pid=pid,
                    call_id=call_id,
                    egress_hosts=["duckduckgo.com"],
                ),
                _line("evil.example", 443, ts="2026-12-05T10:00:01Z", pid=pid, source="sampler"),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1


def test_model_provider_fails_when_attributed(tmp_path: Path) -> None:
    pid = 5150
    call_id = "provider-call"
    log = tmp_path / "provider.jsonl"
    log.write_text(
        "\n".join(
            [
                _tool("start", "search_web", ts="2026-12-05T10:00:00Z", pid=pid, call_id=call_id),
                _line("api.openai.com", 443, ts="2026-12-05T10:00:01Z", pid=pid, call_id=call_id),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1
    assert is_model_provider_host("api.openai.com")


def test_model_provider_fails_on_sampler_even_when_declared(tmp_path: Path) -> None:
    pid = 5151
    call_id = "declared-provider"
    log = tmp_path / "sampler-provider.jsonl"
    log.write_text(
        "\n".join(
            [
                _tool(
                    "start",
                    "search_web",
                    ts="2026-12-05T10:00:00Z",
                    pid=pid,
                    call_id=call_id,
                    egress_hosts=["api.openai.com"],
                ),
                _line(
                    "api.openai.com",
                    443,
                    ts="2026-12-05T10:00:01Z",
                    pid=pid,
                    source="sampler",
                ),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1


def test_sampler_without_tool_marker_fails(tmp_path: Path) -> None:
    log = tmp_path / "sampler.jsonl"
    log.write_text(
        _line("104.16.0.1", 443, ts="2026-12-05T10:00:00Z", pid=777, source="sampler") + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1