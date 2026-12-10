"""Hermetic keychain backend tests (HEA-258)."""

from __future__ import annotations

import sys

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
from hearth_nb.keychain.security_framework import SecurityFrameworkBackend

SYNTHETIC_ACCOUNT_PREFIX = "synthetic-hea258-"
SYNTHETIC_VALUE = "synthetic-oauth-token-not-real"


class FakeSecurityModule:
    """Records SecAccess / SecItemAdd inputs for unit tests."""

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
        self.trusted_paths: list[str] = []
        self.access_create_descriptors: list[object] = []
        self.access_create_trusted_lists: list[list[object]] = []
        self.sec_item_add_attrs: list[dict[object, object]] = []
        self.sec_item_delete_queries: list[dict[object, object]] = []
        self.sec_item_updates: list[tuple[dict[object, object], dict[object, object]]] = []
        self.fail_trusted_app = False
        self.fail_access_create = False
        self.fail_delete_on_duplicate = False
        self.duplicate_first_add = False

    def SecTrustedApplicationCreateFromPath(self, path: str, _error: object) -> tuple[int, object | None]:
        self.trusted_paths.append(path)
        if self.fail_trusted_app:
            return -50, None
        return 0, f"trusted:{path}"

    def SecAccessCreate(
        self,
        descriptor: object,
        trusted_list: list[object],
        _out: object,
    ) -> tuple[int, object | None]:
        self.access_create_descriptors.append(descriptor)
        self.access_create_trusted_lists.append(list(trusted_list))
        if self.fail_access_create:
            return -51, None
        return 0, "access-ref"

    def SecItemAdd(self, attrs: dict[object, object], _result: object) -> int:
        if self.duplicate_first_add and not self.sec_item_add_attrs:
            self.sec_item_add_attrs.append(dict(attrs))
            return -25299
        self.sec_item_add_attrs.append(dict(attrs))
        return 0

    def SecItemCopyMatching(self, _query: dict[object, object], _result: object) -> tuple[None, int]:
        return None, -25300

    def SecItemUpdate(self, query: dict[object, object], attrs: dict[object, object]) -> int:
        self.sec_item_updates.append((dict(query), dict(attrs)))
        return 0

    def SecItemDelete(self, query: dict[object, object]) -> int:
        self.sec_item_delete_queries.append(dict(query))
        if self.fail_delete_on_duplicate:
            return -1
        return 0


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


def test_sec_item_add_uses_ksec_attr_access_with_one_trusted_app(tmp_path) -> None:
    exe = tmp_path / "hearth-trusted-exe"
    exe.write_bytes(b"")
    fake = FakeSecurityModule()
    resolved = str(exe.resolve())
    backend = SecurityFrameworkBackend(security_module=fake, trusted_executable_path=resolved)
    backend.set(GOOGLE_OAUTH_SERVICE, "synthetic-account", b"synthetic-bytes")

    assert fake.trusted_paths == [resolved]
    assert fake.access_create_descriptors == [f"hearth:{GOOGLE_OAUTH_SERVICE}"]
    assert len(fake.access_create_trusted_lists) == 1
    assert len(fake.access_create_trusted_lists[0]) == 1
    assert fake.access_create_trusted_lists[0][0] == f"trusted:{resolved}"
    assert len(fake.sec_item_add_attrs) == 1
    attrs = fake.sec_item_add_attrs[0]
    assert attrs[fake.kSecAttrAccess] == "access-ref"
    assert attrs[fake.kSecAttrAccessible] == fake.kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
    assert attrs[fake.kSecAttrSynchronizable] is False


def test_fail_closed_when_trusted_app_creation_fails(tmp_path) -> None:
    exe = tmp_path / "hearth-trusted-exe"
    exe.write_bytes(b"")
    fake = FakeSecurityModule()
    fake.fail_trusted_app = True
    backend = SecurityFrameworkBackend(security_module=fake, trusted_executable_path=str(exe.resolve()))
    with pytest.raises(KeychainError) as exc:
        backend.set(GOOGLE_OAUTH_SERVICE, "synthetic-account", b"x")
    assert "SecTrustedApplicationCreateFromPath" in str(exc.value)
    assert fake.sec_item_add_attrs == []


def test_fail_closed_when_sec_access_create_fails(tmp_path) -> None:
    exe = tmp_path / "hearth-trusted-exe"
    exe.write_bytes(b"")
    fake = FakeSecurityModule()
    fake.fail_access_create = True
    backend = SecurityFrameworkBackend(security_module=fake, trusted_executable_path=str(exe.resolve()))
    with pytest.raises(KeychainError) as exc:
        backend.set(GOOGLE_OAUTH_SERVICE, "synthetic-account", b"x")
    assert "SecAccessCreate" in str(exc.value)
    assert fake.sec_item_add_attrs == []


def test_sec_access_create_argument_order_descriptor_then_trusted_list(tmp_path) -> None:
    exe = tmp_path / "hearth-trusted-exe"
    exe.write_bytes(b"")
    fake = FakeSecurityModule()
    backend = SecurityFrameworkBackend(security_module=fake, trusted_executable_path=str(exe.resolve()))
    backend.set(GOOGLE_OAUTH_SERVICE, "synthetic-account", b"bytes")
    assert fake.access_create_descriptors == [f"hearth:{GOOGLE_OAUTH_SERVICE}"]
    assert len(fake.access_create_trusted_lists) == 1
    assert len(fake.access_create_trusted_lists[0]) == 1


def test_duplicate_item_deletes_then_readds_with_acl(tmp_path) -> None:
    exe = tmp_path / "hearth-trusted-exe"
    exe.write_bytes(b"")
    fake = FakeSecurityModule()
    fake.duplicate_first_add = True
    backend = SecurityFrameworkBackend(security_module=fake, trusted_executable_path=str(exe.resolve()))
    backend.set(GOOGLE_OAUTH_SERVICE, "synthetic-dup", b"second-value")
    assert len(fake.sec_item_delete_queries) == 1
    assert len(fake.sec_item_add_attrs) == 2
    assert fake.sec_item_add_attrs[1][fake.kSecAttrAccess] == "access-ref"
    assert fake.sec_item_updates == []


def test_duplicate_item_fail_closed_when_delete_fails(tmp_path) -> None:
    exe = tmp_path / "hearth-trusted-exe"
    exe.write_bytes(b"")
    fake = FakeSecurityModule()
    fake.duplicate_first_add = True
    fake.fail_delete_on_duplicate = True
    backend = SecurityFrameworkBackend(security_module=fake, trusted_executable_path=str(exe.resolve()))
    with pytest.raises(KeychainError) as exc:
        backend.set(GOOGLE_OAUTH_SERVICE, "synthetic-dup", b"x")
    assert "SecItemDelete" in str(exc.value)
    assert len(fake.sec_item_add_attrs) == 1