"""hearth-nb egress summarize policy (HEA-158)."""

from __future__ import annotations

import json
from pathlib import Path

from hearth_nb.egress_policy import summarize
from hearth_nb.egress_policy import is_model_provider_host


def _line(host: str, port: int, *, ts: str, pid: int, source: str = "audit-hook") -> str:
    return json.dumps(
        {"ts": ts, "host": host, "port": port, "resolved": host, "pid": pid, "source": source}
    )


def _tool(phase: str, tool: str, *, ts: str, pid: int) -> str:
    return json.dumps({"kind": "tool", "phase": phase, "tool": tool, "pid": pid, "ts": ts})


def test_attributed_search_web_passes(tmp_path: Path) -> None:
    pid = 4242
    log = tmp_path / "ok.jsonl"
    log.write_text(
        "\n".join(
            [
                _tool("start", "search_web", ts="2026-12-05T10:00:00Z", pid=pid),
                _line("duckduckgo.com", 443, ts="2026-12-05T10:00:01Z", pid=pid),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid),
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


def test_model_provider_fails_when_attributed(tmp_path: Path) -> None:
    pid = 5150
    log = tmp_path / "provider.jsonl"
    log.write_text(
        "\n".join(
            [
                _tool("start", "search_web", ts="2026-12-05T10:00:00Z", pid=pid),
                _line("api.openai.com", 443, ts="2026-12-05T10:00:01Z", pid=pid),
                _tool("end", "search_web", ts="2026-12-05T10:00:02Z", pid=pid),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1
    assert is_model_provider_host("api.openai.com")


def test_sampler_without_tool_marker_fails(tmp_path: Path) -> None:
    log = tmp_path / "sampler.jsonl"
    log.write_text(
        _line("104.16.0.1", 443, ts="2026-12-05T10:00:00Z", pid=777, source="sampler") + "\n",
        encoding="utf-8",
    )
    assert summarize(log) == 1