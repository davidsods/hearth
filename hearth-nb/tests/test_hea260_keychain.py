"""HEA-260 acceptance gaps: no argv secrets, keychain-only callers, no env override."""

from __future__ import annotations

import json
import logging
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hearth_nb import telegram_token_source as token_source
from hearth_nb import test_bot_token as bot_tokens
from hearth_nb.google.client_config import load_client_config, store_client_config_json
from hearth_nb.google.models import GoogleOAuthToken
from hearth_nb.google.oauth_storage import KeychainGoogleTokenStorage
from hearth_nb.google_oauth_keychain import (
    get_oauth_refresh_token,
    set_oauth_client_id,
    set_oauth_client_secret,
    set_oauth_refresh_token,
)
from hearth_nb.keychain import (
    GOOGLE_OAUTH_SERVICE,
    HEARTH_KEYCHAIN_ITEMS,
    KeychainError,
    api as keychain_api,
    get_secret,
    memory_keychain_backend,
    set_backend_for_tests,
    set_secret,
)
from hearth_nb.keychain import security_framework
from hearth_nb.keychain.security_framework import SecurityFrameworkBackend
from hearth_nb.tavily_search import load_tavily_api_key
from hearth_nb.test_bot_token import ALLOWED_TEST_BOTS, read_keychain_token
from test_hearth_nb_keychain import DATA_PROTECTION_FLAG, FakeDataProtectionSecurity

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

    def SecItemCopyMatching(self, query: dict[object, object], _result: object) -> tuple[int, bytes | None]:
        service = str(query[self.kSecAttrService])
        account = str(query[self.kSecAttrAccount])
        raw = self.stored.get((service, account))
        if raw is None:
            return -25300, None
        return 0, raw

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


@pytest.fixture
def fake_dp_security(monkeypatch):
    fake = FakeDataProtectionSecurity()
    monkeypatch.setitem(sys.modules, "Security", fake)
    monkeypatch.setattr(keychain_api, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(security_framework, "sys", SimpleNamespace(platform="darwin"))
    set_backend_for_tests(None)
    yield fake
    set_backend_for_tests(None)


def test_runtime_keychain_items_match_shared_registry(monkeypatch, fake_dp_security):
    monkeypatch.setenv(DATA_PROTECTION_FLAG, "1")
    token = GoogleOAuthToken("synthetic-access", "synthetic-refresh", 1234, frozenset({"synthetic-scope"}))
    storage = KeychainGoogleTokenStorage()
    storage.save(token)
    store_client_config_json(json.dumps({"installed": {"client_id": "synthetic"}}))
    set_oauth_refresh_token(_SYNTHETIC_SECRET)
    set_oauth_client_id("synthetic-id")
    set_oauth_client_secret(_SYNTHETIC_SECRET)

    google_items = {
        ("hearth-google-oauth", "default"),
        ("hearth-google-oauth", "refresh"),
        ("hearth-google-client", "desktop"),
        ("hearth-google-client", "client-id"),
        ("hearth-google-client", "client-secret"),
    }
    assert fake_dp_security.items.keys() == google_items
    assert storage.load() == token
    assert load_client_config().client_id == "synthetic"
    assert get_oauth_refresh_token() == _SYNTHETIC_SECRET

    tavily_item = ("hearth-tavily", "api-key")
    bot_items = {(bot, "bot-token") for bot in ALLOWED_TEST_BOTS}
    roundtrip_items = {("hearth.telegram-roundtrip", account) for account in ("api_id", "api_hash", "session")}
    for item in bot_items | {tavily_item} | roundtrip_items:
        set_secret(*item, _SYNTHETIC_SECRET)
    assert load_tavily_api_key() == _SYNTHETIC_SECRET
    for bot in ALLOWED_TEST_BOTS:
        assert read_keychain_token(bot) == _SYNTHETIC_SECRET
    assert set(fake_dp_security.reads) >= bot_items | {tavily_item}
    assert fake_dp_security.items.keys() == set(HEARTH_KEYCHAIN_ITEMS)
    assert len(HEARTH_KEYCHAIN_ITEMS) == len(fake_dp_security.items)


def test_data_protection_rejects_unregistered_writes(monkeypatch, fake_dp_security):
    monkeypatch.setenv(DATA_PROTECTION_FLAG, "1")
    with pytest.raises(KeychainError, match="not registered"):
        set_secret(GOOGLE_OAUTH_SERVICE, _ACCOUNT, _SYNTHETIC_SECRET)
    backend = SecurityFrameworkBackend(security_module=fake_dp_security, force_data_protection=True)
    with pytest.raises(KeychainError, match="not registered"):
        backend.set("unregistered-service", "refresh", _SYNTHETIC_SECRET.encode())
    assert fake_dp_security.items == {}
    assert fake_dp_security.sec_item_add_attrs == []


@pytest.mark.parametrize("status", [-34018, -25300, 0])
def test_data_protection_is_authoritative_for_test_bot_tokens(
    monkeypatch, fake_dp_security, tmp_path, status,
):
    bot = next(iter(ALLOWED_TEST_BOTS))
    item = (bot, "bot-token")
    monkeypatch.setenv(DATA_PROTECTION_FLAG, "1")
    monkeypatch.setenv(bot_tokens.BOT_ENV_VAR, bot)
    monkeypatch.setenv(bot_tokens.TOKEN_ENV_VAR, "alternate-process-token")
    monkeypatch.setenv(token_source.TEST_DAEMON_ENV, "0")
    monkeypatch.delenv(token_source.LAUNCH_AGENT_LABEL_ENV, raising=False)
    monkeypatch.delenv(token_source.PRODUCTION_OPT_IN_ENV, raising=False)
    vault = bot_tokens.test_bot_vault_path(tmp_path)
    vault.parent.mkdir(parents=True)
    vault.write_text("alternate-vault-token\n", encoding="utf-8")
    vault.chmod(0o600)
    env_file = bot_tokens.test_bot_env_path(tmp_path)
    env_file.write_text(f"{bot_tokens.ENV_VAR}=alternate-env-file-token\n", encoding="utf-8")
    env_file.chmod(0o600)
    explicit = tmp_path / "explicit-token"
    explicit.write_text("alternate-explicit-token\n", encoding="utf-8")
    explicit.chmod(0o600)
    monkeypatch.setenv(token_source.TOKEN_FILE_ENV, str(explicit))
    sentinel = _SubprocessSentinel()
    monkeypatch.setattr(subprocess, "run", sentinel.run)

    fake_dp_security.read_status = status
    fake_dp_security.items[item] = _SYNTHETIC_SECRET.encode()
    dp_ref = token_source.TokenSourceRef(token_source.TokenSourceKind.TEST, token_source.TEST_DP_KEYCHAIN_ID)
    if status == -34018:
        for resolve in (bot_tokens.find_test_bot_token, token_source.locate_test_token_source):
            with pytest.raises(KeychainError, match="-34018"):
                resolve(tmp_path)
        with pytest.raises(KeychainError, match="-34018"):
            token_source.resolve_nb_telegram_token_source(tmp_path, cutover_enabled=False)
        with pytest.raises(KeychainError, match="-34018"):
            token_source.load_token_for_source(dp_ref, tmp_path)
    else:
        assert bot_tokens.find_test_bot_token(tmp_path) == (None if status else _SYNTHETIC_SECRET)
        ref = token_source.resolve_nb_telegram_token_source(tmp_path, cutover_enabled=False)
        assert ref == (None if status else dp_ref)
        if ref:
            assert token_source.load_token_for_source(ref, tmp_path) == _SYNTHETIC_SECRET
    assert set(fake_dp_security.reads) == {item}
    assert sentinel.calls == []
    with pytest.raises(RuntimeError, match="require the data-protection Keychain"):
        token_source.load_token_for_source(token_source.classify_token_file_path(explicit, tmp_path), tmp_path)


def test_data_protection_missing_entitlement_never_uses_alternate_sources(
    monkeypatch, fake_dp_security, tmp_path, caplog,
):
    monkeypatch.setenv(DATA_PROTECTION_FLAG, "1")
    monkeypatch.setenv("HEARTH_GOOGLE_OAUTH_REFRESH_TOKEN", _SYNTHETIC_SECRET)
    monkeypatch.setenv("HEARTH_TAVILY_API_KEY", _SYNTHETIC_SECRET)
    monkeypatch.setenv("HEARTH_TEST_BOT_TOKEN", _SYNTHETIC_SECRET)
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"HEARTH_GOOGLE_OAUTH_REFRESH_TOKEN={_SYNTHETIC_SECRET}\n", encoding="utf-8")
    monkeypatch.setenv("HEARTH_ENV_FILE", str(dotenv))
    monkeypatch.chdir(tmp_path)
    sentinel = _SubprocessSentinel()
    monkeypatch.setattr(subprocess, "run", sentinel.run)
    fake_dp_security.read_status = fake_dp_security.add_status = -34018
    item = ("hearth-google-oauth", "refresh")
    fake_dp_security.delete_errors[item] = -34018

    calls = [
        (get_oauth_refresh_token, ()),
        (set_oauth_refresh_token, (_SYNTHETIC_SECRET,)),
        (keychain_api.delete_secret, item),
        (load_tavily_api_key, ()),
        (read_keychain_token, (next(iter(ALLOWED_TEST_BOTS)),)),
    ]
    with caplog.at_level(logging.DEBUG):
        for operation, args in calls:
            with pytest.raises(KeychainError, match=r"-34018.*missing entitlement") as caught:
                operation(*args)
            assert _SYNTHETIC_SECRET not in str(caught.value)
    assert _SYNTHETIC_SECRET not in caplog.text
    assert fake_dp_security.trusted_paths == fake_dp_security.access_create_descriptors == []
    assert sentinel.calls == []
    assert list(tmp_path.iterdir()) == [dotenv]


def test_keychain_list_items_module_cli(monkeypatch):
    monkeypatch.delenv(DATA_PROTECTION_FLAG, raising=False)
    monkeypatch.delenv("HEARTH_NB_OS_EGRESS_ENFORCE", raising=False)
    proc = subprocess.run(
        [sys.executable, "-m", "hearth_nb", "keychain", "list-items"],
        check=True, capture_output=True, text=True,
    )
    assert proc.stdout.splitlines() == [f"{service}\t{account}" for service, account in HEARTH_KEYCHAIN_ITEMS]
    assert proc.stderr == ""


@pytest.mark.parametrize("failure", [None, -34018, -50])
def test_keychain_purge_module_cli(monkeypatch, fake_dp_security, capsys, failure):
    monkeypatch.setenv(DATA_PROTECTION_FLAG, "0")
    monkeypatch.delenv("HEARTH_NB_OS_EGRESS_ENFORCE", raising=False)
    monkeypatch.setattr(sys, "argv", ["hearth_nb", "keychain", "purge-data-protection"])
    # Other registered items are already missing. A second item verifies that
    # purge continues after a per-item error and only targets the registry.
    present = ("hearth.telegram-roundtrip", "session")
    unrelated = ("unrelated", "account")
    fake_dp_security.items = dict.fromkeys((present, unrelated), _SYNTHETIC_SECRET.encode())
    if failure is not None:
        fake_dp_security.delete_errors[HEARTH_KEYCHAIN_ITEMS[0]] = failure

    with pytest.raises(SystemExit) as caught:
        runpy.run_module("hearth_nb", run_name="__main__")

    assert caught.value.code == int(failure is not None)
    assert [fake_dp_security._item_key(query) for query in fake_dp_security.sec_item_delete_queries] == list(
        HEARTH_KEYCHAIN_ITEMS
    )
    assert set(fake_dp_security.items) == {unrelated}
    output = capsys.readouterr()
    assert output.out == ""
    if failure is None:
        assert output.err == ""
    else:
        assert f"status={failure}" in output.err
        assert "Traceback" not in output.err
        assert _SYNTHETIC_SECRET not in output.err
