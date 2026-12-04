"""HEA-69 regression eval policy fixtures."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
TELEGRAM_TOOLS = REPO / "evals/reliability-telegram-tools.yaml"
POLICY = REPO / "docs/REGRESSION-EVAL-POLICY.md"


def _load_cases(path: Path) -> list[dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return list(data.get("cases") or [])


def test_policy_doc_exists() -> None:
    assert POLICY.is_file()


def test_telegram_tools_suite_size() -> None:
    cases = _load_cases(TELEGRAM_TOOLS)
    assert len(cases) >= 15


def test_hea65_named_regression_case() -> None:
    names = {c.get("name") for c in _load_cases(TELEGRAM_TOOLS)}
    assert "hea65_web_search_telegram_casual" in names


def test_cases_document_source() -> None:
    for case in _load_cases(TELEGRAM_TOOLS):
        meta = case.get("metadata") or {}
        assert meta.get("source"), f"case {case.get('name')!r} missing metadata.source"


def test_hea_ticket_naming_pattern() -> None:
    names = {c.get("name") for c in _load_cases(TELEGRAM_TOOLS)}
    assert any(re.match(r"hea\d+_", n or "") for n in names)


def test_ci_bugfix_hint_script_runs() -> None:
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, str(REPO / "scripts/ci-check-bugfix-regression-eval.py")],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0