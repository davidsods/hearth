"""Tests for local crash reporting (opt-in, redacted, on-disk only)."""

from __future__ import annotations

import json
from pathlib import Path

from hearth_daemon.crash_reporting import (
    build_report_payload,
    crash_reports_dir,
    record_error,
    redact_text,
)


def test_redact_text_masks_tokens_and_email() -> None:
    fake_secret = "AAFakeTestTokenForRedactionCheckOnlyxx"
    raw = (
        f"HEARTH_TELEGRAM_BOT_TOKEN=123456789:{fake_secret} "
        "Bearer sk-live-abc user@example.com +1-555-0100"
    )
    out = redact_text(raw)
    assert fake_secret not in out
    assert "user@example.com" not in out
    assert "sk-live-abc" not in out
    assert "REDACTED" in out


def test_record_error_writes_json_when_enabled(tmp_path: Path) -> None:
    try:
        raise ValueError("boom with HEARTH_WHATSAPP_ACCESS_TOKEN=secret")
    except ValueError as exc:
        path = record_error(
            tmp_path,
            exc,
            enabled=True,
            max_files=5,
            origin="test",
        )
    assert path is not None
    assert path.parent == crash_reports_dir(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["exception_type"] == "ValueError"
    assert "secret" not in payload["message"]
    assert payload["origin"] == "test"


def test_record_error_skipped_when_disabled(tmp_path: Path) -> None:
    path = record_error(
        tmp_path,
        RuntimeError("nope"),
        enabled=False,
        max_files=5,
        origin="test",
    )
    assert path is None
    assert not crash_reports_dir(tmp_path).exists()


def test_build_report_payload_includes_version() -> None:
    payload = build_report_payload(RuntimeError("x"), origin="unit")
    assert payload["product"] == "hearth-daemon"
    assert "version" in payload