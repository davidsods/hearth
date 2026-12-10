"""Twin tests for evals/features/hea259-oauth-redaction.yaml (HEA-259)."""

from __future__ import annotations

from pathlib import Path

import yaml

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals/features/hea259-oauth-redaction.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]


def test_eval_yaml_lists_hea259_smoke_case() -> None:
    assert _YAML.is_file()
    assert any(c["name"] == "redact-smoke" for c in _CASES)