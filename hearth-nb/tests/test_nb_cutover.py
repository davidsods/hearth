from __future__ import annotations

from pathlib import Path

import pytest

from hearth_nb.cutover import (
    MissingTelegramToken,
    assert_nb_bootstrap_allowed,
    assert_resolved_source_allowed,
    nb_cutover_enabled,
)
from hearth_nb.telegram_token_source import (
    PRODUCTION_VAULT_ID,
    TEST_BOT_ENV_ID,
    TOKEN_FILE_ENV,
    TokenSourceKind,
    locate_production_token_source,
    locate_test_token_source,
    resolve_nb_telegram_token_source,
)


def _production_vault(home: Path) -> None:
    secrets = home / "Library/Application Support/Hearth/secrets"
    secrets.mkdir(parents=True, exist_ok=True)
    (secrets / "telegram-bot-token").write_text("redacted-token\n", encoding="utf-8")


def _test_bot_env(home: Path) -> None:
    hearth = home / ".hearth"
    hearth.mkdir()
    (hearth / "test-bot.env").write_text("HEARTH_TELEGRAM_BOT_TOKEN=test-only\n", encoding="utf-8")


def test_production_source_detected_by_vault_path_only(tmp_path: Path) -> None:
    _production_vault(tmp_path)
    ref = locate_production_token_source(tmp_path)
    assert ref is not None
    assert ref.kind == TokenSourceKind.PRODUCTION
    assert ref.identifier == PRODUCTION_VAULT_ID


def test_test_bot_env_source(tmp_path: Path) -> None:
    _test_bot_env(tmp_path)
    ref = locate_test_token_source(tmp_path)
    assert ref is not None
    assert ref.kind == TokenSourceKind.TEST
    assert ref.identifier == TEST_BOT_ENV_ID


def test_production_and_test_on_disk_resolves_test_when_test_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.delenv(TOKEN_FILE_ENV, raising=False)
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: False)
    _production_vault(tmp_path)
    _test_bot_env(tmp_path)
    ref = resolve_nb_telegram_token_source(tmp_path)
    assert ref is not None
    assert ref.kind == TokenSourceKind.TEST
    assert ref.identifier == TEST_BOT_ENV_ID
    assert_resolved_source_allowed(tmp_path)
    assert_nb_bootstrap_allowed(tmp_path)


def test_test_daemon_missing_test_source_fails_without_production_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.delenv(TOKEN_FILE_ENV, raising=False)
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: False)
    _production_vault(tmp_path)
    with pytest.raises(RuntimeError, match="refusing to fall back to production"):
        resolve_nb_telegram_token_source(tmp_path)


def test_explicit_token_file_missing_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv(TOKEN_FILE_ENV, str(tmp_path / "missing-test.env"))
    _production_vault(tmp_path)
    with pytest.raises(RuntimeError, match="refusing to fall back"):
        resolve_nb_telegram_token_source(tmp_path)


def test_cutover_on_resolves_production_when_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_LAUNCH_AGENT_LABEL", "com.hearth.nb")
    monkeypatch.delenv("HEARTH_NB_PRODUCTION_TOKEN", raising=False)
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    _production_vault(tmp_path)
    _test_bot_env(tmp_path)
    ref = resolve_nb_telegram_token_source(tmp_path, cutover_enabled=True)
    assert ref is not None
    assert ref.kind == TokenSourceKind.PRODUCTION
    assert ref.identifier == PRODUCTION_VAULT_ID


def test_cutover_without_prod_label_stays_on_test_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An old com.hearth.nb-test job has no HEARTH_NB_TEST_DAEMON and is not relabeled."""
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    monkeypatch.delenv("HEARTH_LAUNCH_AGENT_LABEL", raising=False)
    monkeypatch.delenv("HEARTH_NB_PRODUCTION_TOKEN", raising=False)
    monkeypatch.delenv(TOKEN_FILE_ENV, raising=False)
    _production_vault(tmp_path)
    _test_bot_env(tmp_path)
    ref = resolve_nb_telegram_token_source(tmp_path, cutover_enabled=True)
    assert ref is not None
    assert ref.kind == TokenSourceKind.TEST
    assert ref.identifier == TEST_BOT_ENV_ID


def test_cutover_with_nb_test_label_does_not_select_production(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_LAUNCH_AGENT_LABEL", "com.hearth.nb-test")
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    monkeypatch.delenv("HEARTH_NB_PRODUCTION_TOKEN", raising=False)
    _production_vault(tmp_path)
    _test_bot_env(tmp_path)
    ref = resolve_nb_telegram_token_source(tmp_path, cutover_enabled=True)
    assert ref is not None
    assert ref.kind == TokenSourceKind.TEST


def test_explicit_production_opt_in_selects_production_when_cutover_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_LAUNCH_AGENT_LABEL", raising=False)
    monkeypatch.setenv("HEARTH_NB_PRODUCTION_TOKEN", "1")
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    _production_vault(tmp_path)
    ref = resolve_nb_telegram_token_source(tmp_path, cutover_enabled=True)
    assert ref is not None
    assert ref.identifier == PRODUCTION_VAULT_ID


def test_cutover_without_opt_in_refuses_when_no_test_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_LAUNCH_AGENT_LABEL", raising=False)
    monkeypatch.delenv("HEARTH_NB_PRODUCTION_TOKEN", raising=False)
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    _production_vault(tmp_path)
    with pytest.raises(RuntimeError, match="com.hearth.nb") as caught:
        resolve_nb_telegram_token_source(tmp_path, cutover_enabled=True)
    assert "redacted-token" not in str(caught.value)


def test_resolved_production_blocked_without_cutover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_NB_CUTOVER", raising=False)
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    monkeypatch.setenv("HEARTH_LAUNCH_AGENT_LABEL", "com.hearth.nb")
    monkeypatch.delenv("HEARTH_NB_PRODUCTION_TOKEN", raising=False)
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: False)
    _production_vault(tmp_path)
    vault = tmp_path / "Library/Application Support/Hearth/secrets/telegram-bot-token"
    monkeypatch.setenv(TOKEN_FILE_ENV, str(vault))
    ref = resolve_nb_telegram_token_source(tmp_path)
    assert ref is not None
    assert ref.kind == TokenSourceKind.PRODUCTION
    assert ref.identifier == PRODUCTION_VAULT_ID
    with pytest.raises(RuntimeError, match=PRODUCTION_VAULT_ID):
        assert_resolved_source_allowed(tmp_path)


def test_bootstrap_succeeds_with_cutover_prod_vault_and_no_test_token(
    tmp_path: Path,
) -> None:
    """The installer is not com.hearth.nb. Cutover on plus a prod vault must still install.

    This is the command scripts/hearth-nb-bootstrap.sh runs. It must not read the token.
    """
    import subprocess
    import sys

    probe = "999999999:FAKE_BOOTSTRAP_VAULT"
    vault = tmp_path / "Library/Application Support/Hearth/secrets"
    vault.mkdir(parents=True)
    (vault / "telegram-bot-token").write_text(probe + "\n", encoding="utf-8")
    src = Path(__file__).resolve().parents[1] / "src"
    code = """
import hearth_nb.telegram_token_source as token_source

def forbid(*_args, **_kwargs):
    raise SystemExit("loaded-token")

token_source.read_token_file = forbid
token_source.load_token_for_source = forbid
import hearth_nb.cutover as cutover
cutover.nb_cutover_enabled = lambda: True
import hearth_nb.test_bot_token as tokens
tokens.verify_test_bot_token = forbid
tokens._fetch_get_me = forbid
from hearth_nb.bootstrap_guard import main
main()
"""
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(src),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert "loaded-token" not in proc.stderr
    assert "loaded-token" not in proc.stdout
    assert probe not in proc.stderr
    assert probe not in proc.stdout


def test_bootstrap_guard_refusal_is_exit_2_and_does_not_load_token(tmp_path: Path) -> None:
    """Cutover is forced off in-process so a Mac defaults setting cannot change this."""
    import subprocess
    import sys

    probe = "999999999:FAKE_BOOTSTRAP_VAULT"
    vault = tmp_path / "Library/Application Support/Hearth/secrets"
    vault.mkdir(parents=True)
    token_file = vault / "telegram-bot-token"
    token_file.write_text(probe + "\n", encoding="utf-8")
    src = Path(__file__).resolve().parents[1] / "src"
    code = """
import hearth_nb.telegram_token_source as token_source

def forbid(*_args, **_kwargs):
    raise SystemExit("loaded-token")

token_source.read_token_file = forbid
token_source.load_token_for_source = forbid
import hearth_nb.cutover as cutover
cutover.nb_cutover_enabled = lambda: False
from hearth_nb.bootstrap_guard import main
main()
"""
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(src),
        "PYTHONDONTWRITEBYTECODE": "1",
        "HEARTH_NB_TOKEN_FILE": str(token_file),
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 2, proc.stderr
    assert "cutover" in proc.stderr
    assert "could not start" not in proc.stderr
    assert "loaded-token" not in proc.stderr
    assert "loaded-token" not in proc.stdout
    assert probe not in proc.stderr
    assert probe not in proc.stdout


def test_bootstrap_guard_missing_token_file_is_not_a_prod_refusal(tmp_path: Path) -> None:
    import subprocess
    import sys

    src = Path(__file__).resolve().parents[1] / "src"
    code = """
import hearth_nb.cutover as cutover
cutover.nb_cutover_enabled = lambda: False
import hearth_nb.telegram_token_source as token_source

def forbid(*_args, **_kwargs):
    raise SystemExit("loaded-token")

token_source.read_token_file = forbid
token_source.load_token_for_source = forbid
from hearth_nb.bootstrap_guard import main
main()
"""
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(src),
        "PYTHONDONTWRITEBYTECODE": "1",
        "HEARTH_NB_TOKEN_FILE": str(tmp_path / "missing-token"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 4, proc.stderr
    assert "HEARTH_NB_TOKEN_FILE" in proc.stderr
    assert "until cutover" not in proc.stderr
    assert "loaded-token" not in proc.stderr
    assert "loaded-token" not in proc.stdout


def test_telegram_command_refusal_exits_2_without_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    from hearth_nb.__main__ import main

    monkeypatch.setattr(sys, "argv", ["hearth_nb", "telegram"])

    def _refuse(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("refuses the production Telegram token")

    monkeypatch.setattr("hearth_nb.cutover.assert_nb_may_use_telegram_source", _refuse)
    with pytest.raises(SystemExit) as caught:
        main()
    assert caught.value.code == 2
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert "refuses the production Telegram token" in err


def test_prod_label_and_empty_home_exits_cleanly_without_traceback(tmp_path: Path) -> None:
    """LaunchAgent com.hearth.nb with no token must not crash-loop via a traceback."""
    import subprocess
    import sys

    src = Path(__file__).resolve().parents[1] / "src"
    proc = subprocess.run(
        [sys.executable, "-m", "hearth_nb", "telegram"],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(src),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HEARTH_LAUNCH_AGENT_LABEL": "com.hearth.nb",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert "Traceback" not in proc.stderr
    assert "Traceback" not in proc.stdout
    assert proc.stderr.strip()
    assert "token" in proc.stderr.lower() or "cutover" in proc.stderr
    # The child reads the real account's cutover default (HOME is ignored on purpose), so the
    # wording depends on the host: a cut-over Mac asks for a token, any other host refuses prod.
    from hearth_nb.cutover import nb_cutover_enabled

    if nb_cutover_enabled():
        assert "No Telegram bot token configured" in proc.stderr
    else:
        assert "not allowed" in proc.stderr or "not configured" in proc.stderr or "test bot" in proc.stderr


def test_bootstrap_guard_does_not_import_third_party(tmp_path: Path) -> None:
    import subprocess
    import sys

    src = Path(__file__).resolve().parents[1] / "src"
    code = """
import sys

class _Block:
    def find_spec(self, fullname, path, target=None):
        root = fullname.split(".")[0]
        if root in sys.stdlib_module_names or root == "hearth_nb":
            return None
        raise ImportError("third-party " + fullname)

sys.meta_path.insert(0, _Block())
from hearth_nb.bootstrap_guard import main
main()
"""
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(src),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 5, proc.stderr
    assert "third-party" not in proc.stderr
    assert "Traceback" not in proc.stderr
    assert "token" in proc.stderr.lower() or "cutover" in proc.stderr


def test_bootstrap_refuses_when_no_token_source_is_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cutover off does not select the production vault, so there is no token to run with."""
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: False)
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    monkeypatch.delenv("HEARTH_LAUNCH_AGENT_LABEL", raising=False)
    monkeypatch.delenv("HEARTH_NB_PRODUCTION_TOKEN", raising=False)
    monkeypatch.delenv(TOKEN_FILE_ENV, raising=False)
    _production_vault(tmp_path)
    assert resolve_nb_telegram_token_source(tmp_path) is None
    with pytest.raises(MissingTelegramToken) as caught:
        assert_nb_bootstrap_allowed(tmp_path)
    assert "redacted-token" not in str(caught.value)
    assert "token" in str(caught.value).lower() or "cutover" in str(caught.value)


def test_cutover_env_does_not_enable_cutover(monkeypatch: pytest.MonkeyPatch) -> None:
    """The env var is ignored even when the host looks like a Mac with defaults."""
    monkeypatch.setenv("HEARTH_NB_CUTOVER", "1")
    monkeypatch.setattr("hearth_nb.cutover.sys.platform", "darwin")
    seen: dict[str, str] = {}

    def _run(_args: object, **kwargs: object) -> object:
        seen.update(kwargs.get("env") or {})

        class _Completed:
            returncode = 0
            stdout = "0\n"

        return _Completed()

    monkeypatch.setattr("hearth_nb.cutover.subprocess.run", _run)
    assert nb_cutover_enabled() is False
    assert "HEARTH_NB_CUTOVER" not in seen


def test_env_label_does_not_classify_file_as_test_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.telegram_token_source import (
        classify_token_file_path,
        explicit_token_file_needs_getme_proof,
    )

    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    token_file = tmp_path / "planted-token-file"
    token_file.write_text("000000000:FAKE_NOT_A_TOKEN\n", encoding="utf-8")
    ref = classify_token_file_path(token_file, tmp_path)
    assert ref.kind != TokenSourceKind.TEST
    assert ref.identifier == "explicit-token-file"
    assert explicit_token_file_needs_getme_proof(ref) is True


def test_named_file_under_nb_test_is_not_reread_as_the_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.telegram_token_source import classify_token_file_path, load_token_for_source

    named = tmp_path / ".hearth" / "nb-test" / "other-token"
    named.parent.mkdir(parents=True)
    named_token = "111111111:FAKE_NAMED_NOT_VAULT"
    vault_token = "222222222:FAKE_VAULT_NOT_NAMED"
    named.write_text(named_token + "\n", encoding="utf-8")
    vault_dir = tmp_path / ".hearth" / "nb-test" / "secrets"
    vault_dir.mkdir()
    (vault_dir / "telegram-bot-token").write_text(vault_token + "\n", encoding="utf-8")
    monkeypatch.setenv(TOKEN_FILE_ENV, str(named))
    ref = classify_token_file_path(named, tmp_path)
    assert ref.identifier == "explicit-token-file"
    loaded = load_token_for_source(ref, tmp_path)
    assert loaded == named_token
    assert loaded != vault_token


def test_cutover_probe_uses_absolute_defaults_and_ignores_env_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import pwd

    from hearth_nb import cutover

    monkeypatch.setattr(cutover.sys, "platform", "darwin")
    monkeypatch.setenv("PATH", "/tmp/evil-bin")
    monkeypatch.setenv("HOME", "/tmp/planted-home")
    monkeypatch.setenv("PYTHONPATH", "/tmp/evil-py")
    monkeypatch.setenv("HEARTH_NB_CUTOVER", "1")
    monkeypatch.setenv("DYLD_INSERT_LIBRARIES", "/tmp/evil.dylib")
    seen: dict[str, object] = {}

    def _run(args: list[str], **kwargs: object) -> object:
        seen["args"] = args
        seen["env"] = kwargs.get("env")

        class _Proc:
            returncode = 0
            stdout = "0\n"

        return _Proc()

    monkeypatch.setattr(cutover.subprocess, "run", _run)
    assert nb_cutover_enabled() is False
    assert seen["args"] == [
        "/usr/bin/defaults",
        "read",
        "com.hearth.app",
        "hearthNbCutoverEnabled",
    ]
    env = seen["env"]
    assert isinstance(env, dict)
    assert env["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
    assert env["HOME"] == pwd.getpwuid(os.getuid()).pw_dir
    assert env["HOME"] != "/tmp/planted-home"
    assert "HEARTH_NB_CUTOVER" not in env
    assert "PYTHONPATH" not in env
    assert "DYLD_INSERT_LIBRARIES" not in env