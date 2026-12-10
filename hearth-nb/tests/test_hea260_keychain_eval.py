"""Twin tests for evals/features/hea260-keychain-backend.yaml (HEA-260)."""

from __future__ import annotations

from pathlib import Path

import yaml

from hearth_nb.google_oauth_keychain import get_oauth_refresh_token, set_oauth_refresh_token
from hearth_nb.keychain import memory_keychain_backend, set_backend_for_tests

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals/features/hea260-keychain-backend.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_SYNTHETIC_VALUE = "synthetic-hea260-eval-token"


def test_eval_yaml_lists_hea260_smoke_case() -> None:
    assert any(c["name"] == "agent-smoke-unchanged" for c in _CASES)


def test_google_oauth_caller_uses_memory_keychain_only() -> None:
    """Hermetic roundtrip for the keychain-only Google OAuth caller."""
    set_backend_for_tests(memory_keychain_backend())
    try:
        assert get_oauth_refresh_token() is None
        set_oauth_refresh_token(_SYNTHETIC_VALUE)
        assert get_oauth_refresh_token() == _SYNTHETIC_VALUE
    finally:
        set_backend_for_tests(None)