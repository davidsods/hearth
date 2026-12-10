"""Hermetic keychain backend tests (HEA-258)."""

from __future__ import annotations

import sys
import uuid

import pytest

from hearth_nb.keychain import (
    GOOGLE_OAUTH_SERVICE,
    KeychainError,
    delete_secret,
    get_secret,
    memory_keychain_backend,
    set_backend_for_tests,
    set_secret,
)

SYNTHETIC_ACCOUNT_PREFIX = "synthetic-hea258-"
SYNTHETIC_VALUE = "synthetic-oauth-token-not-real"


@pytest.fixture
def memory_backend() -> None:
    set_backend_for_tests(memory_keychain_backend())
    yield
    set_backend_for_tests(None)


def test_memory_roundtrip(memory_backend: None) -> None:
    account = f"{SYNTHETIC_ACCOUNT_PREFIX}roundtrip"
    assert get_secret(GOOGLE_OAUTH_SERVICE, account) is None
    set_secret(GOOGLE_OAUTH_SERVICE, account, SYNTHETIC_VALUE)
    assert get_secret(GOOGLE_OAUTH_SERVICE, account) == SYNTHETIC_VALUE
    assert delete_secret(GOOGLE_OAUTH_SERVICE, account) is True
    assert get_secret(GOOGLE_OAUTH_SERVICE, account) is None
    assert delete_secret(GOOGLE_OAUTH_SERVICE, account) is False


def test_service_allowlist_rejects_unknown(memory_backend: None) -> None:
    with pytest.raises(KeychainError) as exc:
        get_secret("hearth-tavily", "api-key")
    assert "allowlist" in str(exc.value)
    assert "hearth-tavily" in str(exc.value)
    assert SYNTHETIC_VALUE not in str(exc.value)


def test_account_validation(memory_backend: None) -> None:
    with pytest.raises(KeychainError):
        set_secret(GOOGLE_OAUTH_SERVICE, "", SYNTHETIC_VALUE)


def test_keychain_error_has_no_secret_material(memory_backend: None) -> None:
    with pytest.raises(KeychainError) as exc:
        raise KeychainError(
            operation="set",
            service=GOOGLE_OAUTH_SERVICE,
            account="refresh",
            status=-50,
        )
    msg = str(exc.value)
    assert SYNTHETIC_VALUE not in msg
    assert "refresh" in msg


def test_set_overwrites(memory_backend: None) -> None:
    account = f"{SYNTHETIC_ACCOUNT_PREFIX}overwrite"
    set_secret(GOOGLE_OAUTH_SERVICE, account, "first-synthetic")
    set_secret(GOOGLE_OAUTH_SERVICE, account, "second-synthetic")
    assert get_secret(GOOGLE_OAUTH_SERVICE, account) == "second-synthetic"


def test_linux_default_backend_unavailable() -> None:
    if sys.platform == "darwin":
        pytest.skip("macOS uses Security.framework backend")
    set_backend_for_tests(None)
    with pytest.raises(KeychainError) as exc:
        get_secret(GOOGLE_OAUTH_SERVICE, "refresh")
    assert "macOS" in str(exc.value)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS login keychain integration")
def test_security_framework_roundtrip() -> None:
    """Writes a synthetic item to the real login keychain; always deleted in ``finally``."""
    set_backend_for_tests(None)
    account = f"{SYNTHETIC_ACCOUNT_PREFIX}{uuid.uuid4().hex[:16]}"
    probe = f"synthetic-{uuid.uuid4().hex}"
    try:
        set_secret(GOOGLE_OAUTH_SERVICE, account, probe)
        assert get_secret(GOOGLE_OAUTH_SERVICE, account) == probe
    finally:
        delete_secret(GOOGLE_OAUTH_SERVICE, account)
    assert get_secret(GOOGLE_OAUTH_SERVICE, account) is None


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS login keychain integration")
def test_security_framework_get_missing_returns_none() -> None:
    set_backend_for_tests(None)
    account = f"{SYNTHETIC_ACCOUNT_PREFIX}missing-{uuid.uuid4().hex[:12]}"
    assert get_secret(GOOGLE_OAUTH_SERVICE, account) is None