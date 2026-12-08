"""hearth-nb doctor pre-cutover checks."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from hearth_nb.doctor import (
    CheckResult,
    _check_data_dir_writable,
    _check_os_egress_sandbox,
    _check_python,
    run_doctor,
)


def test_doctor_reports_all_check_names(capsys: pytest.CaptureFixture[str], monkeypatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", "/tmp/hearth-doctor-test-data")
    results = [
        CheckResult("python", True, "ok"),
        CheckResult("os_egress_sandbox", True, "ok"),
        CheckResult("telegram_token", True, "ok"),
        CheckResult("data_dir", True, "ok"),
        CheckResult("local_backup", True, "ok"),
        CheckResult("ollama", True, "ok"),
    ]

    code = run_doctor(
        version=(3, 12, 9),
        checks=[
            lambda r=results[0]: r,
            lambda r=results[1]: r,
            lambda r=results[2]: r,
            lambda r=results[3]: r,
            lambda r=results[4]: r,
            lambda r=results[5]: r,
        ],
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    names = [item["name"] for item in payload["checks"]]
    assert names == [
        "python",
        "os_egress_sandbox",
        "telegram_token",
        "data_dir",
        "local_backup",
        "ollama",
    ]


def test_doctor_os_egress_fails_when_enforce_on_without_sandbox_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_OS_EGRESS_ENFORCE", "1")
    monkeypatch.delenv("HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE", raising=False)
    result = _check_os_egress_sandbox()
    if sys.platform == "darwin":
        assert result.ok is False
        assert "SANDBOX_ACTIVE" in result.detail
    else:
        assert result.ok is False
        assert "macOS" in result.detail


def test_doctor_fails_when_data_dir_is_not_writable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("not-a-directory", encoding="utf-8")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(blocked))
    result = _check_data_dir_writable()
    assert result.ok is False
    assert "writable" in result.detail.lower() or "Cannot write" in result.detail


def test_doctor_python_check_matches_runtime_tests() -> None:
    bad = _check_python((3, 15, 0))
    assert bad.ok is False
    good = _check_python((3, 12, 9))
    assert good.ok is True