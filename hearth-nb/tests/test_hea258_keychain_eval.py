"""Twin tests for evals/features/hea258-security-keychain.yaml (HEA-258 prereq B)."""

from __future__ import annotations

from pathlib import Path

import yaml

from hearth_nb.keychain import (
    GOOGLE_OAUTH_SERVICE,
    delete_secret,
    get_secret,
    memory_keychain_backend,
    set_backend_for_tests,
    set_secret,
)

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals/features/hea258-security-keychain.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_SYNTHETIC_VALUE = "synthetic-hea258-eval-token"
_SYNTHETIC_ACCOUNT = "synthetic-hea258-eval-account"


def test_eval_yaml_lists_hea258_smoke_case() -> None:
    assert any(c["name"] == "agent-smoke-unchanged" for c in _CASES)


def test_memory_backend_matches_eval_prereq() -> None:
    """Hermetic keychain roundtrip expected before Google connect wiring."""
    set_backend_for_tests(memory_keychain_backend())
    try:
        assert get_secret(GOOGLE_OAUTH_SERVICE, _SYNTHETIC_ACCOUNT) is None
        set_secret(GOOGLE_OAUTH_SERVICE, _SYNTHETIC_ACCOUNT, _SYNTHETIC_VALUE)
        assert get_secret(GOOGLE_OAUTH_SERVICE, _SYNTHETIC_ACCOUNT) == _SYNTHETIC_VALUE
    finally:
        delete_secret(GOOGLE_OAUTH_SERVICE, _SYNTHETIC_ACCOUNT)
        set_backend_for_tests(None)