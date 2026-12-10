"""HEA-260 acceptance gaps: no argv secrets, keychain-only callers, no env override."""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

import pytest

from hearth_nb.google_oauth_keychain import (
    get_oauth_refresh_token,
    set_oauth_refresh_token,
)
from hearth_nb.keychain import (
    GOOGLE_OAUTH_SERVICE,
    get_secret,
    memory_keychain_backend,
    set_backend_for_tests,
    set_secret,
)
from hearth_nb.keychain.security_framework import SecurityFrameworkBackend

_SYNTHETIC_SECRET = "synthetic-hea260-never-log-or-argv"
_ACCOUNT = "synthetic-hea260-account"
_ENV_OVERRIDE_KEYS = (
    "HEARTH_KEYCHAIN_BACKEND",
    "HEARTH_GOOGLE_OAUTH_REFRESH_TOKEN",
    "HEARTH_GOOGLE_OAUTH_TOKEN",
    "HEARTH_GOOGLE_REFRESH_TOKEN",
    "GOOGLE_OAUTH_REFRESH_TOKEN",
)


class _SubprocessSentinel:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def run(self, *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append((args, kwargs))
        raise AssertionError("subprocess.run must not be used for keychain secrets")

    def popen(self, *args: object, **kwargs: object) -> object:
        self.calls.append((args, kwargs))
        raise AssertionError("subprocess.Popen must not be used for keychain secrets")

    def call(self, *args: object, **kwargs: object) -> int:
        self.calls.append((args, kwargs))
        raise AssertionError("subprocess.call must not be used for keychain secrets")


class FakeSecurityModule:
    """Minimal fake for argv/logging tests."""

    kSecClass = "kSecClass"
    kSecClassGenericPassword = "kSecClassGenericPassword"
    kSecAttrService = "kSecAttrService"
    kSecAttrAccount = "kSecAttrAccount"
    kSecAttrSynchronizable = "kSecAttrSynchronizable"
    kSecValueData = "kSecValueData"
    kSecAttrAccessible = "kSecAttrAccessible"
    kSecAttrAccess = "kSecAttrAccess"
    kSecAttrLabel = "kSecAttrLabel"
    kSecReturnData = "kSecReturnData"
    kSecMatchLimit = "kSecMatchLimit"
    kSecMatchLimitOne = "kSecMatchLimitOne"
    kSecUseAuthenticationUI = "kSecUseAuthenticationUI"
    kSecUseAuthenticationUIFail = "kSecUseAuthenticationUIFail"
    kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly = (
        "kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly"
    )

    def __init__(self) -> None:
        self.stored: dict[tuple[str, str], bytes] = {}
        self.sec_item_add_attrs: list[dict[object, object]] = []

    def SecTrustedApplicationCreateFromPath(self, path: str, _error: object) -> tuple[int, object | None]:
        return 0, f"trusted:{path}"

    def SecAccessCreate(
        self,
        descriptor: object,
        trusted_list: list[object],
        _out: object,
    ) -> tuple[int, object | None]:
        return 0, "access-ref"

    def SecItemAdd(self, attrs: dict[object, object], _result: object) -> int:
        service = str(attrs[self.kSecAttrService])
        account = str(attrs[self.kSecAttrAccount])
        value = attrs[self.kSecValueData]
        self.stored[(service, account)] = bytes(value) if isinstance(value, (bytes, bytearray)) else b""
        self.sec_item_add_attrs.append(dict(attrs))
        return 0

    def SecItemCopyMatching(self, query: dict[object, object], _result: object) -> tuple[bytes | None, int]:
        service = str(query[self.kSecAttrService])
        account = str(query[self.kSecAttrAccount])
        raw = self.stored.get((service, account))
        if raw is None:
            return None, -25300
        return raw, 0

    def SecItemDelete(self, query: dict[object, object]) -> int:
        service = str(query[self.kSecAttrService])
        account = str(query[self.kSecAttrAccount])
        if self.stored.pop((service, account), None) is None:
            return -25300
        return 0


@pytest.fixture
def memory_backend() -> None:
    set_backend_for_tests(memory_keychain_backend())
    yield
    set_backend_for_tests(None)


def test_security_framework_source_has_no_subprocess_reference() -> None:
    import ast

    path = Path(__file__).resolve().parents[1] / "src" / "hearth_nb" / "keychain" / "security_framework.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "subprocess"
        if isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            raise AssertionError("security_framework must not import subprocess")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess":
                raise AssertionError("security_framework must not call subprocess")
    text = path.read_text(encoding="utf-8")
    assert "security -A" not in text
    assert '["security"' not in text


def test_secrets_never_passed_to_subprocess_or_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    exe = tmp_path / "hearth-trusted-exe"
    exe.write_bytes(b"")
    fake = FakeSecurityModule()
    backend = SecurityFrameworkBackend(security_module=fake, trusted_executable_path=str(exe.resolve()))
    sentinel = _SubprocessSentinel()
    monkeypatch.setattr(subprocess, "run", sentinel.run)
    monkeypatch.setattr(subprocess, "Popen", sentinel.popen)
    monkeypatch.setattr(subprocess, "call", sentinel.call)

    secret_bytes = _SYNTHETIC_SECRET.encode("utf-8")
    with caplog.at_level(logging.DEBUG, logger="hearth_nb"):
        backend.set(GOOGLE_OAUTH_SERVICE, _ACCOUNT, secret_bytes)
        got = backend.get(GOOGLE_OAUTH_SERVICE, _ACCOUNT)

    assert got == secret_bytes
    assert sentinel.calls == []
    combined = caplog.text + str(sentinel.calls)
    assert _SYNTHETIC_SECRET not in combined


def test_memory_api_secrets_never_in_subprocess_or_logs(
    memory_backend: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sentinel = _SubprocessSentinel()
    monkeypatch.setattr(subprocess, "run", sentinel.run)
    monkeypatch.setattr(subprocess, "Popen", sentinel.popen)
    monkeypatch.setattr(subprocess, "call", sentinel.call)

    with caplog.at_level(logging.DEBUG, logger="hearth_nb"):
        set_secret(GOOGLE_OAUTH_SERVICE, _ACCOUNT, _SYNTHETIC_SECRET)
        assert get_secret(GOOGLE_OAUTH_SERVICE, _ACCOUNT) == _SYNTHETIC_SECRET

    assert sentinel.calls == []
    assert _SYNTHETIC_SECRET not in caplog.text


@pytest.mark.parametrize("env_key", _ENV_OVERRIDE_KEYS)
def test_env_vars_do_not_override_keychain_reads(
    memory_backend: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env_key: str,
) -> None:
    monkeypatch.setenv(env_key, _SYNTHETIC_SECRET)
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"{env_key}={_SYNTHETIC_SECRET}\n", encoding="utf-8")
    monkeypatch.setenv("HEARTH_ENV_FILE", str(dotenv))

    assert get_oauth_refresh_token() is None
    set_oauth_refresh_token("stored-in-keychain-only")
    assert get_oauth_refresh_token() == "stored-in-keychain-only"
    assert get_oauth_refresh_token() != _SYNTHETIC_SECRET


def test_linux_backend_still_ignores_env_without_memory_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.platform == "darwin":
        pytest.skip("non-darwin only")
    set_backend_for_tests(None)
    for key in _ENV_OVERRIDE_KEYS:
        monkeypatch.setenv(key, _SYNTHETIC_SECRET)
    with pytest.raises(Exception) as exc:
        get_oauth_refresh_token()
    assert "macOS" in str(exc.value)
    assert _SYNTHETIC_SECRET not in str(exc.value)