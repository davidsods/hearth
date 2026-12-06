"""hearth-nb egress summarize policy (HEA-158 / HEA-163 / HEA-161)."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from hearth_nb.egress_policy import egress_eval_mode_enabled
from hearth_nb.egress_policy import is_model_provider_host
from hearth_nb.egress_policy import log_tool_phase
from hearth_nb.egress_policy import log_tool_redirect
from hearth_nb.egress_policy import summarize
from hearth_nb.egress_policy import user_egress_tool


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


def _old_engine_scope(pids: list[int], *, ts: str = "2026-12-05T09:59:59Z") -> str:
    return json.dumps(
        {
            "kind": "egress_scope",
            "engine": "old",
            "old_engine_pids": pids,
            "ts": ts,
        }
    )


def _tool(
    phase: str,
    tool: str,
    *,
    ts: str,
    pid: int,
    call_id: str,
    egress_hosts: list[str] | None = None,
    egress_resolved_ips: list[str] | None = None,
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
    if phase == "start" and egress_resolved_ips is not None:
        row["egress_resolved_ips"] = egress_resolved_ips
    return json.dumps(row)


def _fake_getaddrinfo(ip_by_host: dict[str, list[str]]):
    def _getaddrinfo(host: str, port: object, *args: object, **kwargs: object) -> list[tuple]:
        canonical = host.strip().lower().rstrip(".")
        addrs = ip_by_host.get(canonical, ip_by_host.get(host, []))
        if not addrs:
            raise OSError(f"no addrinfo for {host!r}")
        family = socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (addr, 0)) for addr in addrs]

    return _getaddrinfo


def test_attributed_search_web_non_provider_host_fails(tmp_path: Path) -> None:
    pid = 4243
    call_id = "search-evil"
    log = tmp_path / "evil-provider.jsonl"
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
                _line("evil.example", 443, ts="2026-12-05T10:00:01Z", pid=pid, call_id=call_id),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1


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


def test_sampler_raw_ip_passes_with_pinned_ips_despite_summarize_dns_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HEA-164: match call-time resolved IPs, not a fresh getaddrinfo at summarize."""
    pid = 9010
    call_id = "pin-ok"
    log = tmp_path / "pin-pass.jsonl"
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
                    egress_resolved_ips=["104.16.1.1"],
                ),
                _line("104.16.1.1", 443, ts="2026-12-05T10:00:01Z", pid=pid, source="sampler"),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"html.duckduckgo.com": ["9.9.9.9"]}),
    )
    assert summarize(log) == 0


def test_sampler_raw_ip_passes_old_log_via_summarize_dns_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-HEA-164 logs without egress_resolved_ips resolve declared hosts at summarize."""
    pid = 9012
    call_id = "legacy-pass"
    log = tmp_path / "legacy-pass.jsonl"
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
                _line("104.16.9.9", 443, ts="2026-12-05T10:00:01Z", pid=pid, source="sampler"),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"html.duckduckgo.com": ["104.16.9.9"]}),
    )
    assert summarize(log) == 0


def test_sampler_raw_ip_old_log_ignores_pins_when_key_absent_despite_drift_at_pin_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pinned rows win: summarize does not call getaddrinfo when egress_resolved_ips was stored."""
    pid = 9013
    call_id = "legacy-no-fallback"
    log = tmp_path / "legacy-skip.jsonl"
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
                    egress_resolved_ips=["104.16.1.1"],
                ),
                _line("9.9.9.9", 443, ts="2026-12-05T10:00:01Z", pid=pid, source="sampler"),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    def _boom(*_args: object, **_kwargs: object) -> list[tuple]:
        raise AssertionError("summarize must not resolve DNS when pins are on the span")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    assert summarize(log) == 1


def test_sampler_raw_ip_fails_when_only_in_later_dns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = 9011
    call_id = "pin-fail"
    log = tmp_path / "pin-miss.jsonl"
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
                    egress_resolved_ips=["1.2.3.4"],
                ),
                _line("9.9.9.9", 443, ts="2026-12-05T10:00:01Z", pid=pid, source="sampler"),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"duckduckgo.com": ["9.9.9.9"]}),
    )
    assert summarize(log) == 1


def test_resolution_failure_at_span_open_fails_closed_for_sampler_ip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_path = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log_path))
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo({}))
    log_tool_phase(
        "start",
        "search_web",
        call_id="fail-resolve",
        egress_hosts=["missing.example"],
    )
    start = json.loads(log_path.read_text(encoding="utf-8").splitlines()[0])
    assert start.get("egress_resolved_ips") == []

    pid = int(start["pid"])
    start_ts = str(start["ts"])
    log_path.write_text(
        "\n".join(
            [
                json.dumps(start, separators=(",", ":")),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid, call_id="fail-resolve"),
                _line("203.0.113.50", 443, ts=start_ts, pid=pid, source="sampler"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"missing.example": ["203.0.113.50"]}),
    )
    assert summarize(log_path) == 1


def test_research_web_page_non_argument_non_redirect_host_fails(tmp_path: Path) -> None:
    """Host is neither URL argument nor a recorded redirect → FAIL (HEA-172)."""
    pid = 4399
    call_id = "research-bad-host"
    log = tmp_path / "research-bad.jsonl"
    log.write_text(
        "\n".join(
            [
                _tool(
                    "start",
                    "research_web_page",
                    ts="2026-12-05T10:00:00Z",
                    pid=pid,
                    call_id=call_id,
                    egress_hosts=["example.com"],
                ),
                _line("evil.example", 443, ts="2026-12-05T10:00:01Z", pid=pid, call_id=call_id),
                _tool(
                    "end",
                    "research_web_page",
                    ts="2026-12-05T10:00:02Z",
                    pid=pid,
                    call_id=call_id,
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1


def test_model_provider_fails_with_concurrent_web_tool_spans(tmp_path: Path) -> None:
    pid = 5160
    search_id = "search-open"
    research_id = "research-open"
    log = tmp_path / "dual-span-provider.jsonl"
    log.write_text(
        "\n".join(
            [
                _tool(
                    "start",
                    "search_web",
                    ts="2026-12-05T10:00:00Z",
                    pid=pid,
                    call_id=search_id,
                    egress_hosts=["duckduckgo.com"],
                ),
                _tool(
                    "start",
                    "research_web_page",
                    ts="2026-12-05T10:00:00Z",
                    pid=pid,
                    call_id=research_id,
                    egress_hosts=["example.com"],
                ),
                _line(
                    "api.openai.com",
                    443,
                    ts="2026-12-05T10:00:01Z",
                    pid=pid,
                    call_id=search_id,
                ),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid, call_id=search_id),
                _tool(
                    "end",
                    "research_web_page",
                    ts="2026-12-05T10:00:02Z",
                    pid=pid,
                    call_id=research_id,
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1


def test_research_web_page_redirect_target_passes_unknown_fails(tmp_path: Path) -> None:
    pid = 4400
    call_id = "research-redirect"
    log = tmp_path / "research-redirect.jsonl"
    log.write_text(
        "\n".join(
            [
                _tool(
                    "start",
                    "research_web_page",
                    ts="2026-12-05T10:00:00Z",
                    pid=pid,
                    call_id=call_id,
                    egress_hosts=["example.com"],
                ),
                json.dumps(
                    {
                        "kind": "tool",
                        "phase": "redirect",
                        "tool": "research_web_page",
                        "tool_call_id": call_id,
                        "from_host": "example.com",
                        "to_host": "cdn.example.com",
                        "pid": pid,
                        "ts": "2026-12-05T10:00:00Z",
                    }
                ),
                _line("cdn.example.com", 443, ts="2026-12-05T10:00:01Z", pid=pid, call_id=call_id),
                _line("evil.example", 443, ts="2026-12-05T10:00:01Z", pid=pid, call_id=call_id),
                _tool(
                    "end",
                    "research_web_page",
                    ts="2026-12-05T10:00:02Z",
                    pid=pid,
                    call_id=call_id,
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1


def test_log_tool_redirect_records_from_and_to(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_path = tmp_path / "redirect.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log_path))
    with user_egress_tool("research_web_page", declared_hosts=("example.com",)):
        log_tool_redirect("research_web_page", "example.com", "cdn.example.com")
    row = json.loads(log_path.read_text(encoding="utf-8").splitlines()[1])
    assert row["phase"] == "redirect"
    assert row["from_host"] == "example.com"
    assert row["to_host"] == "cdn.example.com"


def test_eval_mode_fails_declared_search_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_EGRESS_EVAL_MODE", "1")
    assert egress_eval_mode_enabled()
    pid = 4500
    call_id = "eval-search"
    log = tmp_path / "eval-mode.jsonl"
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
    assert summarize(log) == 1


def test_untagged_nb_child_pid_is_graded_not_out_of_scope(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    nb_root = 4242
    nb_child = 4243
    call_id = "nb-child"
    log = tmp_path / "nb-child.jsonl"
    log.write_text(
        "\n".join(
            [
                _tool(
                    "start",
                    "search_web",
                    ts="2026-12-05T10:00:00Z",
                    pid=nb_root,
                    call_id=call_id,
                    egress_hosts=["duckduckgo.com"],
                ),
                _line("evil.example", 443, ts="2026-12-05T10:00:01Z", pid=nb_child),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=nb_root, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1
    printed = capsys.readouterr().out
    assert "OUT_OF_SCOPE" not in printed
    assert "FAIL (unattributed)" in printed


def test_old_engine_pid_and_descendant_out_of_scope(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old_root = 8181
    old_child = 8182
    log = tmp_path / "old-scope.jsonl"
    log.write_text(
        "\n".join(
            [
                _old_engine_scope([old_root, old_child]),
                _tool(
                    "start",
                    "search_web",
                    ts="2026-12-05T10:00:00Z",
                    pid=4242,
                    call_id="nb-span",
                    egress_hosts=["duckduckgo.com"],
                ),
                _line("tracker.old", 443, ts="2026-12-05T10:00:00Z", pid=old_root),
                json.dumps(
                    {
                        "ts": "2026-12-05T10:00:00Z",
                        "host": "helper.old",
                        "port": 443,
                        "resolved": "helper.old",
                        "pid": old_child,
                        "source": "audit-hook",
                        "engine": "old",
                    }
                ),
                _line("duckduckgo.com", 443, ts="2026-12-05T10:00:01Z", pid=4242, call_id="nb-span"),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=4242, call_id="nb-span"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 0
    printed = capsys.readouterr().out
    assert printed.count("OUT_OF_SCOPE (old engine)") == 2
    assert "tracker.old:443" in printed
    assert "helper.old:443" in printed


def test_nb_root_descendant_stays_in_scope(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    nb_root = 5000
    nb_child = 5001
    call_id = "nb-descendant"
    log = tmp_path / "nb-descendant.jsonl"
    log.write_text(
        "\n".join(
            [
                _tool(
                    "start",
                    "search_web",
                    ts="2026-12-05T10:00:00Z",
                    pid=nb_root,
                    call_id=call_id,
                    egress_hosts=["duckduckgo.com"],
                ),
                _line(
                    "duckduckgo.com",
                    443,
                    ts="2026-12-05T10:00:01Z",
                    pid=nb_root,
                    call_id=call_id,
                ),
                _line("evil.example", 443, ts="2026-12-05T10:00:01Z", pid=nb_child),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=nb_root, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1
    printed = capsys.readouterr().out
    assert "OUT_OF_SCOPE" not in printed
    assert "FAIL (unattributed)" in printed


def test_mixed_log_model_provider_from_old_engine_still_fails(tmp_path: Path) -> None:
    old_pid = 8181
    nb_pid = 4242
    call_id = "nb-ok"
    log = tmp_path / "mixed-provider.jsonl"
    log.write_text(
        "\n".join(
            [
                _old_engine_scope([old_pid]),
                _tool(
                    "start",
                    "search_web",
                    ts="2026-12-05T10:00:00Z",
                    pid=nb_pid,
                    call_id=call_id,
                    egress_hosts=["duckduckgo.com"],
                ),
                _line("api.openai.com", 443, ts="2026-12-05T10:00:00Z", pid=old_pid),
                _line("duckduckgo.com", 443, ts="2026-12-05T10:00:01Z", pid=nb_pid, call_id=call_id),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=nb_pid, call_id=call_id),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1


def test_log_tool_phase_pins_resolved_ips_at_span_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_path = tmp_path / "live.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log_path))
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"duckduckgo.com": ["104.16.2.2", "104.16.2.3"]}),
    )
    log_tool_phase(
        "start",
        "search_web",
        call_id="live-pin",
        egress_hosts=["duckduckgo.com"],
    )
    start = json.loads(log_path.read_text(encoding="utf-8").splitlines()[0])
    assert start["egress_resolved_ips"] == ["104.16.2.2", "104.16.2.3"]


_PIN_PID = 4242
_PIN_CALL = "pooled-search"
_PIN_IP = "198.51.100.20"
_PIN_LOCAL = "192.0.2.10:49152"


def _sample(
    ts: str,
    *,
    pid: int = _PIN_PID,
    host: str = _PIN_IP,
    local: str = _PIN_LOCAL,
    socket_id: str | None = "0xabc",
) -> str:
    row: dict[str, object] = {
        "ts": ts,
        "host": host,
        "port": 443,
        "resolved": host,
        "pid": pid,
        "local_endpoint": local,
        "source": "sampler",
    }
    if socket_id is not None:
        row["socket_id"] = socket_id
    return json.dumps(row)


def _pin_span(start: str = "2026-12-06T10:00:00Z", end: str = "2026-12-06T10:00:02Z") -> list[str]:
    return [
        _tool(
            "start",
            "search_web",
            ts=start,
            pid=_PIN_PID,
            call_id=_PIN_CALL,
            egress_hosts=["duckduckgo.com"],
            egress_resolved_ips=[_PIN_IP],
        ),
        _tool("end", "search_web", ts=end, pid=_PIN_PID, call_id=_PIN_CALL),
    ]


def _every_second(start_s: int, end_s: int, **kw: object) -> list[str]:
    return [_sample(f"2026-12-06T10:{s // 60:02d}:{s % 60:02d}Z", **kw) for s in range(start_s, end_s + 1)]  # type: ignore[arg-type]


def _summarize_rows(tmp_path: Path, rows: list[str]) -> int:
    log = tmp_path / "pin.jsonl"
    log.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return summarize(log)


def _post_span_lines(out: str, *, after: str = "2026-12-06T10:00:02Z") -> list[str]:
    return [ln for ln in out.splitlines() if ln[:20] > after and "[sampler]" in ln]


def _assert_post_span_all_fail(capsys: pytest.CaptureFixture[str]) -> None:
    out = capsys.readouterr().out
    post = _post_span_lines(out)
    assert post, out
    assert all("FAIL" in ln for ln in post), out
    assert "tool-sampler-pinned" not in out


def test_sampler_socket_seen_in_tool_span_stays_attributed_after_span_ends(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pooled search socket sampled continuously keeps its in-span attribution."""
    rows = _pin_span() + _every_second(1, 60)
    assert _summarize_rows(tmp_path, rows) == 0
    out = capsys.readouterr().out
    assert "FAIL" not in out
    assert f"tool-sampler-pinned call_id={_PIN_CALL}" in out


def test_pinned_socket_cap_boundary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rows = _pin_span() + _every_second(1, 303)  # span ends at :02; cap is 300s
    assert _summarize_rows(tmp_path, rows) == 1
    lines = {ln[:20]: ln for ln in capsys.readouterr().out.splitlines() if "[sampler]" in ln}
    assert "PASS" in lines["2026-12-06T10:05:02Z"]
    assert "FAIL" in lines["2026-12-06T10:05:03Z"]


def test_pinned_socket_gap_boundary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rows = _pin_span() + _every_second(1, 5) + [_sample("2026-12-06T10:00:15Z"), _sample("2026-12-06T10:00:26Z")]
    assert _summarize_rows(tmp_path, rows) == 1
    lines = {ln[:20]: ln for ln in capsys.readouterr().out.splitlines() if "[sampler]" in ln}
    assert "PASS" in lines["2026-12-06T10:00:15Z"]  # 10s gap: still pinned
    assert "FAIL" in lines["2026-12-06T10:00:26Z"]  # 11s gap: pin ended


def test_pin_negative_span_without_end_row(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rows = _pin_span()[:1] + _every_second(1, 5)
    _summarize_rows(tmp_path, rows)
    assert "tool-sampler-pinned" not in capsys.readouterr().out


def test_post_span_row_without_local_endpoint_fails(tmp_path: Path) -> None:
    late = json.loads(_sample("2026-12-06T10:00:06Z"))
    del late["local_endpoint"]
    rows = _pin_span() + _every_second(1, 5) + [json.dumps(late)]
    assert _summarize_rows(tmp_path, rows) == 1


def test_ipv6_loopback_ollama_sampler_row_passes(tmp_path: Path) -> None:
    rows = [
        json.dumps({"ts": "2026-12-06T10:00:01Z", "host": "::1", "port": 11434, "resolved": "::1",
                    "pid": _PIN_PID, "local_endpoint": "[::1]:50000", "source": "sampler"})
    ]
    assert _summarize_rows(tmp_path, rows) == 0


def test_pin_negative_different_local_port_after_span(tmp_path: Path) -> None:
    rows = _pin_span() + _every_second(1, 5) + [_sample("2026-12-06T10:00:06Z", local="192.0.2.10:49153")]
    assert _summarize_rows(tmp_path, rows) == 1


def test_pin_negative_same_tuple_after_gap(tmp_path: Path) -> None:
    rows = _pin_span() + _every_second(1, 5) + [_sample("2026-12-06T10:00:40Z")]
    assert _summarize_rows(tmp_path, rows) == 1


def test_pin_negative_first_seen_before_span(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_sample("2026-12-06T09:59:59Z")] + _pin_span() + _every_second(0, 5)
    assert _summarize_rows(tmp_path, rows) == 1
    _assert_post_span_all_fail(capsys)


def test_pin_negative_same_endpoints_different_pid(tmp_path: Path) -> None:
    rows = _pin_span() + _every_second(1, 5) + [_sample("2026-12-06T10:00:06Z", pid=9999)]
    assert _summarize_rows(tmp_path, rows) == 1


def test_pin_negative_in_span_disallowed_destination(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _pin_span() + _every_second(1, 5, host="203.0.113.99")
    assert _summarize_rows(tmp_path, rows) == 1
    _assert_post_span_all_fail(capsys)


def test_pin_negative_new_socket_id_on_reused_port(tmp_path: Path) -> None:
    rows = _pin_span() + _every_second(1, 5) + [_sample("2026-12-06T10:00:06Z", socket_id="0xother")]
    assert _summarize_rows(tmp_path, rows) == 1


def test_pooled_socket_reused_by_later_span_restarts_cap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    second = [
        _tool("start", "search_web", ts="2026-12-06T10:04:00Z", pid=_PIN_PID, call_id="second",
              egress_hosts=["duckduckgo.com"], egress_resolved_ips=[_PIN_IP]),
        _tool("end", "search_web", ts="2026-12-06T10:04:02Z", pid=_PIN_PID, call_id="second"),
    ]
    rows = _pin_span() + second + _every_second(1, 400)
    assert _summarize_rows(tmp_path, rows) == 0
    assert "call_id=second" in capsys.readouterr().out
