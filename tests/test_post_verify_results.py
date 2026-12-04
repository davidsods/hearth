"""Post-verify results helper — no network."""

from __future__ import annotations

import json
from pathlib import Path

from hearth_daemon.post_verify_results import format_summary


def test_format_summary_never_echoes_env_secrets(tmp_path: Path, monkeypatch) -> None:
    token = "999999999:ABCDEFGHIJKLMNOPQRSTUVWX"
    monkeypatch.setenv("LINEAR_API_KEY", token)
    report = {
        "suite": "smoke",
        "passed": True,
        "exit_code": 0,
        "duration_s": 12.5,
        "repeats": 2,
        "summary": {"pass_rate": 1.0, "passed_attempts": 10, "attempts": 10},
        "timing": {"first_token_p50_s": 0.8, "first_token_max_s": 1.1, "overhead_p50_s": 0.2},
        "cases": [
            {
                "name": "greeting",
                "attempts": [{"trace_id": "abc123def456", "ok": True}],
            }
        ],
        "error": f"leak {token}",
    }
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    body = format_summary(json.loads(path.read_text(encoding="utf-8")))
    assert token not in body
    assert "12.5" in body
    assert "abc123def456"[:12] in body


def test_dry_run_main(tmp_path: Path, capsys) -> None:
    from hearth_daemon.post_verify_results import main

    report = tmp_path / "report.json"
    report.write_text(
        json.dumps(
            {
                "suite": "smoke",
                "passed": False,
                "exit_code": 1,
                "duration_s": 3,
                "repeats": 1,
                "summary": {"pass_rate": 0.5, "passed_attempts": 1, "attempts": 2},
            }
        ),
        encoding="utf-8",
    )
    rc = main(["--report", str(report), "--pr", "42", "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Telegram round-trip verification" in out
    assert "dry-run" in out