"""Hermetic keychain backend tests (HEA-258)."""

from __future__ import annotations

import sys
from unittest.mock import Mock

import pytest

from hearth_nb.flags import FLAG_REGISTRY, flag_env_value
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
DATA_PROTECTION_FLAG = "HEARTH_NB_KEYCHAIN_DATA_PROTECTION"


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
        self.add_returns_tuple = False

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

    def SecItemAdd(self, attrs: dict[object, object], _result: object) -> int | tuple[int, None]:
        status = -25299 if self.duplicate_first_add and not self.sec_item_add_attrs else 0
        self.sec_item_add_attrs.append(dict(attrs))
        return (status, None) if self.add_returns_tuple else status

    def SecItemCopyMatching(self, _query: dict[object, object], _result: object) -> tuple[int, None]:
        return -25300, None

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


@pytest.mark.parametrize("add_returns_tuple", [False, True])
def test_duplicate_item_deletes_then_readds_with_acl(tmp_path, add_returns_tuple) -> None:
    exe = tmp_path / "hearth-trusted-exe"
    exe.write_bytes(b"")
    fake = FakeSecurityModule()
    fake.duplicate_first_add = True
    fake.add_returns_tuple = add_returns_tuple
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


class FakeDataProtectionSecurity(FakeSecurityModule):
    kSecUseDataProtectionKeychain = "kSecUseDataProtectionKeychain"
    kSecAttrAccessGroup = "kSecAttrAccessGroup"
    access_group = "ABCDE12345.com.hearth.app"

    def __init__(self) -> None:
        super().__init__()
        self.access_groups = ["ABCDE12345.com.hearth.nb", self.access_group]
        self.add_returns_tuple = True
        self.items = {}
        self.reads = []
        self.add_status = self.read_status = self.update_status = 0
        self.delete_errors = {}

    def SecTaskCreateFromSelf(self, allocator):
        assert allocator is None
        return self

    def SecTaskCopyValueForEntitlement(self, task, entitlement, error):
        assert task is self
        assert entitlement == "keychain-access-groups"
        assert error is None
        return self.access_groups, None

    def _item_key(self, query):
        assert query[self.kSecClass] == self.kSecClassGenericPassword
        assert query[self.kSecUseDataProtectionKeychain] is True
        assert query[self.kSecAttrAccessGroup] == self.access_group
        assert query[self.kSecAttrSynchronizable] is False
        assert self.kSecAttrAccess not in query
        return query[self.kSecAttrService], query[self.kSecAttrAccount]

    def SecItemAdd(self, attrs, result):
        assert result is None
        key = self._item_key(attrs)
        assert attrs[self.kSecAttrAccessible] == self.kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        self.sec_item_add_attrs.append(dict(attrs))
        if self.add_status:
            status = self.add_status
        elif key in self.items:
            status = -25299
        else:
            self.items[key] = attrs[self.kSecValueData]
            status = 0
        return (status, None) if self.add_returns_tuple else status

    def SecItemCopyMatching(self, query, result):
        assert result is None
        key = self._item_key(query)
        assert query[self.kSecUseAuthenticationUI] == self.kSecUseAuthenticationUIFail
        assert query[self.kSecReturnData] is True
        assert query[self.kSecMatchLimit] == self.kSecMatchLimitOne
        self.reads.append(key)
        if self.read_status:
            return self.read_status, None
        if key not in self.items:
            return -25300, None
        return 0, memoryview(self.items[key])

    def SecItemUpdate(self, query, attrs):
        key = self._item_key(query)
        assert attrs.keys() == {self.kSecValueData, self.kSecAttrAccessible}
        assert attrs[self.kSecAttrAccessible] == self.kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        self.sec_item_updates.append((dict(query), dict(attrs)))
        if self.update_status:
            return self.update_status
        self.items[key] = attrs[self.kSecValueData]
        return 0

    def SecItemDelete(self, query):
        key = self._item_key(query)
        self.sec_item_delete_queries.append(dict(query))
        if key in self.delete_errors:
            return self.delete_errors[key]
        return 0 if self.items.pop(key, None) is not None else -25300


def test_data_protection_flag_defaults_off(monkeypatch):
    monkeypatch.delenv(DATA_PROTECTION_FLAG, raising=False)
    assert FLAG_REGISTRY[DATA_PROTECTION_FLAG].owner == "HEA-353"
    assert FLAG_REGISTRY[DATA_PROTECTION_FLAG].default is False
    assert flag_env_value(DATA_PROTECTION_FLAG) is False
    monkeypatch.setenv(DATA_PROTECTION_FLAG, "off")
    assert flag_env_value(DATA_PROTECTION_FLAG) is False
    monkeypatch.setenv(DATA_PROTECTION_FLAG, "on")
    assert flag_env_value(DATA_PROTECTION_FLAG) is True


@pytest.mark.parametrize("add_returns_tuple", [False, True])
def test_data_protection_roundtrip_and_update(monkeypatch, add_returns_tuple):
    monkeypatch.setenv(DATA_PROTECTION_FLAG, "1")
    fake = FakeDataProtectionSecurity()
    fake.add_returns_tuple = add_returns_tuple
    backend = SecurityFrameworkBackend(security_module=fake, trusted_executable_path="")
    item = (GOOGLE_OAUTH_SERVICE, "refresh")

    assert backend.get(*item) is None
    backend.set(*item, b"old")
    assert backend.get(*item) == b"old"
    backend.set(*item, b"new")
    assert backend.get(*item) == b"new"
    assert len(fake.sec_item_updates) == 1
    assert fake.sec_item_delete_queries == []
    assert backend.delete(*item) is True
    assert backend.delete(*item) is False
    assert backend.get(*item) is None
    assert fake.trusted_paths == fake.access_create_descriptors == []


@pytest.mark.parametrize("missing_constant", ["kSecUseAuthenticationUI", "kSecUseAuthenticationUIFail"])
def test_data_protection_read_requires_authentication_ui_fail(monkeypatch, missing_constant):
    monkeypatch.delattr(FakeSecurityModule, missing_constant)
    fake = FakeDataProtectionSecurity()
    copy_matching = Mock(return_value=(-25300, None))
    monkeypatch.setattr(fake, "SecItemCopyMatching", copy_matching)
    backend = SecurityFrameworkBackend(security_module=fake, force_data_protection=True)

    with pytest.raises(KeychainError, match="kSecUseAuthenticationUIFail unavailable") as caught:
        backend.get(GOOGLE_OAUTH_SERVICE, "refresh")

    assert (caught.value.operation, caught.value.service, caught.value.account) == (
        "get", GOOGLE_OAUTH_SERVICE, "refresh",
    )
    copy_matching.assert_not_called()


@pytest.mark.parametrize("access_groups", [
    None,
    [],
    "ABCDE12345.com.hearth.app",
    ["com.hearth.app", "ABCDE12345.com.hearth.nb", "ABCDE12345.*"],
    ["ABCDE12345.com.hearth.app", "FGHIJ67890.com.hearth.app"],
])
def test_data_protection_requires_hearth_signing_context(monkeypatch, access_groups):
    monkeypatch.setenv(DATA_PROTECTION_FLAG, "1")
    fake = FakeDataProtectionSecurity()
    fake.access_groups = access_groups
    backend = SecurityFrameworkBackend(security_module=fake)
    item = (GOOGLE_OAUTH_SERVICE, "refresh")

    for operation, args in [(backend.get, item), (backend.set, (*item, b"private")), (backend.delete, item)]:
        with pytest.raises(KeychainError, match=r"-34018.*missing entitlement"):
            operation(*args)
    assert not (fake.reads or fake.sec_item_add_attrs or fake.sec_item_delete_queries)
    assert fake.trusted_paths == fake.access_create_descriptors == []


@pytest.mark.parametrize("data_protection", [False, True])
@pytest.mark.parametrize("method", ["SecItemCopyMatching", "SecItemAdd"])
def test_security_error_omits_result_payload(monkeypatch, data_protection, method):
    monkeypatch.setenv(DATA_PROTECTION_FLAG, "1" if data_protection else "0")
    fake = FakeDataProtectionSecurity() if data_protection else FakeSecurityModule()
    monkeypatch.setattr(fake, method, lambda *_: (-50, SYNTHETIC_VALUE.encode()))
    backend = SecurityFrameworkBackend(security_module=fake)
    item = (GOOGLE_OAUTH_SERVICE, "refresh")
    with pytest.raises(KeychainError) as caught:
        if method == "SecItemAdd":
            backend.set(*item, b"replacement")
        else:
            backend.get(*item)
    assert caught.value.status == -50
    assert SYNTHETIC_VALUE not in str(caught.value) + repr(caught.value)


def test_security_error_omits_malformed_status(monkeypatch):
    monkeypatch.setenv(DATA_PROTECTION_FLAG, "0")
    fake = FakeSecurityModule()
    monkeypatch.setattr(fake, "SecItemCopyMatching", lambda *_: (SYNTHETIC_VALUE, None))
    backend = SecurityFrameworkBackend(security_module=fake)
    with pytest.raises(KeychainError) as caught:
        backend.get(GOOGLE_OAUTH_SERVICE, "refresh")
    assert caught.value.status is None
    assert SYNTHETIC_VALUE not in str(caught.value) + repr(caught.value)


def test_data_protection_failed_update_preserves_value(monkeypatch):
    monkeypatch.setenv(DATA_PROTECTION_FLAG, "1")
    fake = FakeDataProtectionSecurity()
    backend = SecurityFrameworkBackend(security_module=fake)
    item = (GOOGLE_OAUTH_SERVICE, "refresh")
    backend.set(*item, b"previous")
    fake.update_status = -50

    with pytest.raises(KeychainError, match="SecItemUpdate failed"):
        backend.set(*item, b"replacement")
    assert backend.get(*item) == b"previous"
    assert fake.sec_item_delete_queries == []


def test_explicit_test_token_file_under_dp_never_falls_through_to_production(monkeypatch, tmp_path):
    from hearth_nb import telegram_token_source as source
    from hearth_nb import test_bot_token

    test_path = source.test_bot_vault_path(tmp_path)
    prod_path = source.vault_path(tmp_path)
    test_path.parent.mkdir(parents=True, exist_ok=True)
    prod_path.parent.mkdir(parents=True, exist_ok=True)
    test_path.write_text("synthetic-test-token\n")
    prod_path.write_text("synthetic-prod-token\n")

    bot = next(iter(test_bot_token.ALLOWED_TEST_BOTS))
    monkeypatch.setenv("HEARTH_NB_KEYCHAIN_DATA_PROTECTION", "1")
    monkeypatch.setenv(source.TOKEN_FILE_ENV, str(test_path))
    monkeypatch.setenv(source.PRODUCTION_OPT_IN_ENV, "1")
    monkeypatch.setenv(test_bot_token.BOT_ENV_VAR, bot)

    def _missing(*_args, **_kwargs):
        raise KeychainError(operation="get", service=bot, account="bot-token", status=-34018)

    monkeypatch.setattr(test_bot_token, "read_keychain_token", _missing)
    with pytest.raises(KeychainError) as caught:
        source.resolve_nb_telegram_token_source(tmp_path, cutover_enabled=True)
    assert caught.value.status == -34018


def test_default_acl_trusts_the_running_mach_o_not_sys_executable() -> None:
    """Embedded in HearthNBHost, sys.executable is the bundled python, not the running image."""
    fake = FakeSecurityModule()
    SecurityFrameworkBackend(security_module=fake).set(GOOGLE_OAUTH_SERVICE, "synthetic-account", b"synthetic-bytes")
    assert fake.trusted_paths == [None]
    assert fake.access_create_trusted_lists[0] == ["trusted:None"]


def test_hea723_storage_roundtrip_preserves_device_key(monkeypatch, tmp_path):
    from hearth_nb.storage_crypto import StorageCrypto

    monkeypatch.setenv(DATA_PROTECTION_FLAG, "0")
    fake = FakeDataProtectionSecurity()
    credential = (GOOGLE_OAUTH_SERVICE, "refresh")
    fake.items[credential] = b"unrelated-synthetic-credential"
    crypto = StorageCrypto(SecurityFrameworkBackend(security_module=fake))
    payload = b"synthetic-hea723-storage-marker\x00\xff"
    file = tmp_path / "sealed"
    file.write_bytes(crypto.seal(payload))

    sealed = file.read_bytes()
    assert payload[:-2] not in sealed
    keys = fake.items.copy()
    assert keys.pop(credential) == b"unrelated-synthetic-credential"
    assert len(keys) == 1

    # Force a miss just before the add to exercise the duplicate-item path.
    read = fake.SecItemCopyMatching
    initial_miss = True

    def read_with_initial_miss(query, result):
        nonlocal initial_miss
        if initial_miss:
            initial_miss = False
            return -25300, None
        return read(query, result)

    with monkeypatch.context() as patch:
        patch.setattr(fake, "SecItemCopyMatching", read_with_initial_miss)
        reopened = StorageCrypto(SecurityFrameworkBackend(security_module=fake))
        second = reopened.seal(payload)

    assert not initial_miss
    assert fake.items == keys | {credential: b"unrelated-synthetic-credential"}
    assert second != sealed
    assert reopened.open(sealed) == reopened.open(second) == payload


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("missing", "storage key is missing"),
        ("wrong", "wrong key or corrupt data"),
        ("corrupt", "wrong key or corrupt data"),
        ("truncated", "invalid sealed storage payload"),
        ("unavailable", "could not access the storage key"),
    ],
)
def test_hea723_open_refuses_without_exposing_secrets(failure, message):
    import traceback

    from hearth_nb.storage_crypto import StorageCrypto, StorageCryptoError

    fake = FakeDataProtectionSecurity()
    crypto = StorageCrypto(SecurityFrameworkBackend(security_module=fake))
    payload = b"synthetic-hea723-private-payload"
    sealed = crypto.seal(payload)
    item, original_key = next(iter(fake.items.items()))
    wrong_key = b"synthetic-wrong-storage-key-0000"
    if failure == "missing":
        del fake.items[item]
    elif failure == "wrong":
        fake.items[item] = wrong_key
    elif failure == "corrupt":
        sealed = sealed[:-1] + bytes([sealed[-1] ^ 1])
    elif failure == "truncated":
        sealed = sealed[:10]
    else:
        fake.read_status = -50
    before = fake.items.copy()

    with pytest.raises(StorageCryptoError, match=message) as caught:
        crypto.open(sealed)

    rendered = "".join(traceback.format_exception(caught.value))
    for secret in (original_key, wrong_key, payload, sealed):
        assert repr(secret) not in rendered
        assert secret.hex() not in rendered
    assert payload.decode() not in rendered
    assert wrong_key.decode() not in rendered
    assert fake.items == before
