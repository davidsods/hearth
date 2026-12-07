from __future__ import annotations

import logging
import subprocess
import traceback
from pathlib import Path

import pytest

from hearth_nb import test_bot_token as tokens
from hearth_nb.test_bot_token import find_test_bot_token, test_bot_env_path, test_bot_vault_path

BOTS = (
    "hearth_test_davidsods_bot",
    "hearth_test_1_davidsods_bot",
    "hearth_test_2_davidsods_bot",
)
FAKE_IDS = dict(zip((111, 222, 333), BOTS))
FAKE_PROD_ID = 999
PROBE = "000000000:FAKE_TOKEN_REDACTION_PROBE"


@pytest.fixture(autouse=True)
def _hermetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Temp HOME, no ambient config, and no real ``security`` or Telegram call."""

    def _forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("test reached a real subprocess or the network")

    monkeypatch.setenv("HOME", str(tmp_path))
    for name in (tokens.TOKEN_ENV_VAR, tokens.BOT_ENV_VAR, tokens.ALLOWED_IDS_ENV_VAR):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(tokens.subprocess, "run", _forbidden)
    monkeypatch.setattr(tokens.urllib.request, "urlopen", _forbidden)


def _fake_keychain(monkeypatch: pytest.MonkeyPatch, value: str = "keychain-token") -> list[list[str]]:
    calls: list[list[str]] = []

    def _run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, f"{value}\n", "")

    monkeypatch.setattr(tokens.subprocess, "run", _run)
    return calls


def _fake_get_me(monkeypatch: pytest.MonkeyPatch, bot_id: object, username: str = BOTS[0]) -> None:
    payload = {"ok": True, "result": {"id": bot_id, "is_bot": True, "username": username}}
    monkeypatch.setattr(tokens, "_fetch_get_me", lambda _token: payload)


def _configure_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        tokens.ALLOWED_IDS_ENV_VAR, ",".join(f"{i}:{name}" for i, name in FAKE_IDS.items())
    )


def test_find_test_bot_token_prefers_nb_test_vault(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    vault = test_bot_vault_path()
    vault.parent.mkdir(parents=True)
    vault.write_text("vault-token\n", encoding="utf-8")
    test_bot_env_path().parent.mkdir(parents=True, exist_ok=True)
    test_bot_env_path().write_text("HEARTH_TELEGRAM_BOT_TOKEN=env-token\n", encoding="utf-8")
    assert find_test_bot_token() == "vault-token"


def test_find_test_bot_token_reads_test_bot_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    test_bot_env_path().parent.mkdir(parents=True, exist_ok=True)
    test_bot_env_path().write_text("HEARTH_TELEGRAM_BOT_TOKEN=from-env\n", encoding="utf-8")
    assert find_test_bot_token() == "from-env"


def test_source_order_is_vault_then_env_file_then_env_var_then_keychain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_keychain(monkeypatch)
    monkeypatch.setenv(tokens.BOT_ENV_VAR, BOTS[1])
    monkeypatch.setenv(tokens.TOKEN_ENV_VAR, "env-var-token")
    vault, env_file = test_bot_vault_path(), test_bot_env_path()
    vault.parent.mkdir(parents=True)
    vault.write_text("vault-token\n", encoding="utf-8")
    env_file.write_text("HEARTH_TELEGRAM_BOT_TOKEN=env-file-token\n", encoding="utf-8")

    assert find_test_bot_token() == "vault-token"
    vault.unlink()
    assert find_test_bot_token() == "env-file-token"
    env_file.unlink()
    assert find_test_bot_token() == "env-var-token"
    assert calls == []
    monkeypatch.delenv(tokens.TOKEN_ENV_VAR)
    assert find_test_bot_token() == "keychain-token"


def test_production_named_env_var_is_not_a_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_TELEGRAM_BOT_TOKEN", "maybe-production")
    assert find_test_bot_token() is None


@pytest.mark.parametrize("bot", BOTS)
def test_keychain_service_is_the_bot_username(monkeypatch: pytest.MonkeyPatch, bot: str) -> None:
    calls = _fake_keychain(monkeypatch)
    assert find_test_bot_token(bot=f"@{bot}") == "keychain-token"
    assert calls == [["security", "find-generic-password", "-s", bot, "-w"]]


def test_keychain_is_not_read_unless_a_bot_is_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_keychain(monkeypatch)
    assert find_test_bot_token() is None
    assert calls == []


@pytest.mark.parametrize("service", ["hearth_davidsods_bot", "hearth-tavily", "", PROBE])
def test_keychain_refuses_other_services_without_running_security(
    monkeypatch: pytest.MonkeyPatch, service: str
) -> None:
    calls = _fake_keychain(monkeypatch)
    with pytest.raises(ValueError, match="only these test bots") as caught:
        tokens.read_keychain_token(service)
    assert calls == []
    assert PROBE not in str(caught.value) + repr(caught.value)


def test_unknown_selected_bot_is_refused_before_any_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(tokens.TOKEN_ENV_VAR, "env-var-token")
    monkeypatch.setenv(tokens.BOT_ENV_VAR, "hearth_davidsods_bot")
    with pytest.raises(ValueError, match="only these test bots"):
        find_test_bot_token()


@pytest.mark.parametrize(
    "outcome",
    [
        subprocess.CompletedProcess([], 44, "", "not found"),
        subprocess.TimeoutExpired("security", 5, output=PROBE),
        FileNotFoundError("security"),
    ],
)
def test_keychain_failure_means_no_token(monkeypatch: pytest.MonkeyPatch, outcome: object) -> None:
    def _run(*_args: object, **_kwargs: object) -> object:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(tokens.subprocess, "run", _run)
    assert tokens.read_keychain_token(BOTS[0]) is None


@pytest.mark.parametrize(("bot_id", "name"), FAKE_IDS.items())
def test_get_me_accepts_configured_ids(
    monkeypatch: pytest.MonkeyPatch, bot_id: int, name: str
) -> None:
    _configure_ids(monkeypatch)
    _fake_get_me(monkeypatch, bot_id, username=name)
    assert tokens.verify_test_bot_token(PROBE) == name


@pytest.mark.parametrize("bot_id", [FAKE_PROD_ID, None, "111", True, 0])
def test_get_me_refuses_any_other_id_even_with_a_test_username(
    monkeypatch: pytest.MonkeyPatch, bot_id: object
) -> None:
    _configure_ids(monkeypatch)
    _fake_get_me(monkeypatch, bot_id, username=BOTS[0])
    with pytest.raises(RuntimeError, match="not an allowed test bot"):
        tokens.verify_test_bot_token(PROBE)


@pytest.mark.parametrize("payload", [None, [], {"ok": False}, {"ok": True}, {"ok": False, "result": {"id": 111}}])
def test_get_me_refuses_unusable_payloads(monkeypatch: pytest.MonkeyPatch, payload: object) -> None:
    _configure_ids(monkeypatch)
    monkeypatch.setattr(tokens, "_fetch_get_me", lambda _token: payload)
    with pytest.raises(RuntimeError):
        tokens.verify_test_bot_token(PROBE)


def test_missing_ids_fail_closed_without_a_network_call() -> None:
    with pytest.raises(RuntimeError, match=tokens.ALLOWED_IDS_ENV_VAR):
        tokens.verify_test_bot_token(PROBE)


def test_partly_configured_ids_refuse_the_unconfigured_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(tokens.ALLOWED_IDS_ENV_VAR, f"111:{BOTS[0]}")
    _fake_get_me(monkeypatch, 222, username=BOTS[1])
    with pytest.raises(RuntimeError, match="not an allowed test bot"):
        tokens.verify_test_bot_token(PROBE)


def test_token_for_another_lane_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_ids(monkeypatch)
    _fake_get_me(monkeypatch, 111)
    with pytest.raises(RuntimeError, match=f"@{BOTS[0]}.*@{BOTS[1]}"):
        tokens.verify_test_bot_token(PROBE, bot=BOTS[1])


@pytest.mark.parametrize("source", ["vault", "env_file", "env_var", "keychain"])
def test_require_refuses_a_production_token_from_every_source(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    _configure_ids(monkeypatch)
    _fake_get_me(monkeypatch, FAKE_PROD_ID)
    test_bot_vault_path().parent.mkdir(parents=True)
    if source == "vault":
        test_bot_vault_path().write_text(PROBE, encoding="utf-8")
    elif source == "env_file":
        test_bot_env_path().write_text(f"HEARTH_TELEGRAM_BOT_TOKEN={PROBE}\n", encoding="utf-8")
    elif source == "env_var":
        monkeypatch.setenv(tokens.TOKEN_ENV_VAR, PROBE)
    else:
        _fake_keychain(monkeypatch, PROBE)
        monkeypatch.setenv(tokens.BOT_ENV_VAR, BOTS[0])
    with pytest.raises(RuntimeError, match="not an allowed test bot"):
        tokens.require_test_bot_token()


def test_require_returns_a_verified_token(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_ids(monkeypatch)
    _fake_get_me(monkeypatch, 222, username=BOTS[1])
    _fake_keychain(monkeypatch, PROBE)
    monkeypatch.setenv(tokens.BOT_ENV_VAR, BOTS[1])
    assert tokens.require_test_bot_token() == PROBE


def test_token_never_reaches_errors_or_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _configure_ids(monkeypatch)
    monkeypatch.setenv(tokens.TOKEN_ENV_VAR, PROBE)
    urls: list[str] = []

    def _urlopen(url: str, **_kwargs: object) -> None:
        urls.append(url)
        raise OSError(f"could not open {url}")

    monkeypatch.setattr(tokens.urllib.request, "urlopen", _urlopen)
    with pytest.raises(RuntimeError) as caught:
        tokens.require_test_bot_token()
    assert urls == [f"https://api.telegram.org/bot{PROBE}/getMe"]
    error = caught.value
    assert error.__cause__ is None and error.__context__ is None
    logging.getLogger("probe").error("startup failed", exc_info=error)
    text = str(error) + repr(error) + "".join(traceback.format_exception(error)) + caplog.text
    assert "startup failed" in text
    assert PROBE not in text
    assert "FAKE_TOKEN" not in text


def test_env_mapped_prod_id_refused_when_getme_username_is_prod(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A prod id aliased to a test username in the env must still be refused."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv(tokens.ALLOWED_IDS_ENV_VAR, f"{FAKE_PROD_ID}:{BOTS[0]}")
    _fake_get_me(monkeypatch, FAKE_PROD_ID, username="hearth_davidsods_bot")
    with pytest.raises(RuntimeError, match="does not match the allowed test bot") as caught:
        tokens.verify_test_bot_token(PROBE)
    error = caught.value
    assert error.__cause__ is None and error.__context__ is None
    logging.getLogger("probe").error("startup failed", exc_info=error)
    text = str(error) + repr(error) + "".join(traceback.format_exception(error)) + caplog.text
    assert "startup failed" in text
    assert PROBE not in text
    assert "FAKE_TOKEN" not in text


def test_a_token_pasted_into_the_id_config_is_not_echoed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(tokens.ALLOWED_IDS_ENV_VAR, PROBE)
    with pytest.raises(ValueError) as caught:
        tokens.allowed_test_bot_ids()
    assert "FAKE_TOKEN" not in str(caught.value) + repr(caught.value)
