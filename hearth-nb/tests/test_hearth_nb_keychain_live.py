"""Optional login-keychain probe (macOS dev). Not run in CI.

Set ``HEARTH_KEYCHAIN_LIVE=1`` to enable. Uses synthetic values only.
"""

from __future__ import annotations

import os
import sys
import uuid

import pytest

from hearth_nb.keychain import (
    GOOGLE_OAUTH_SERVICE,
    delete_secret,
    get_secret,
    set_backend_for_tests,
    set_secret,
)

_LIVE = os.environ.get("HEARTH_KEYCHAIN_LIVE") == "1"
_SYNTHETIC_ACCOUNT_PREFIX = "synthetic-hea258-"


pytestmark = pytest.mark.skipif(
    not _LIVE or sys.platform != "darwin",
    reason="requires macOS and HEARTH_KEYCHAIN_LIVE=1",
)


def test_security_framework_roundtrip() -> None:
    set_backend_for_tests(None)
    account = f"{_SYNTHETIC_ACCOUNT_PREFIX}{uuid.uuid4().hex[:16]}"
    probe = f"synthetic-{uuid.uuid4().hex}"
    try:
        set_secret(GOOGLE_OAUTH_SERVICE, account, probe)
        assert get_secret(GOOGLE_OAUTH_SERVICE, account) == probe
    finally:
        delete_secret(GOOGLE_OAUTH_SERVICE, account)
    assert get_secret(GOOGLE_OAUTH_SERVICE, account) is None


def test_security_framework_get_missing_returns_none() -> None:
    set_backend_for_tests(None)
    account = f"{_SYNTHETIC_ACCOUNT_PREFIX}missing-{uuid.uuid4().hex[:12]}"
    assert get_secret(GOOGLE_OAUTH_SERVICE, account) is None