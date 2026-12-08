"""Block hearth-nb from production Telegram token until explicit cutover."""

from __future__ import annotations

import os
import pwd
import subprocess
import sys
from pathlib import Path

from hearth_nb.telegram_token_source import (
    LAUNCH_AGENT_LABEL_ENV,
    PROD_LAUNCH_AGENT_LABEL,
    PRODUCTION_OPT_IN_ENV,
    TokenSourceKind,
    explicit_token_file_needs_getme_proof,
    load_token_for_source,
    production_caller_opted_in,
    resolve_nb_telegram_token_source,
)

HEARTH_APP_BUNDLE_ID = "com.hearth.app"
CUTOVER_DEFAULTS_KEY = "hearthNbCutoverEnabled"
# Intentionally not read from process environment: Application Support `.env` is sourced
# by hearth-nb launch/bootstrap wrappers and must not be able to enable cutover.
CUTOVER_ENV_VAR = "HEARTH_NB_CUTOVER"
# Absolute binary. A sourced .env must not be able to put a fake `defaults` on PATH.
DEFAULTS_BIN = "/usr/bin/defaults"
# Fixed lookup path for the probe. Never the process PATH.
CUTOVER_PROBE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


def _truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _account_home() -> str:
    """Account home from the password database, not ``$HOME``.

    A sourced ``.env`` can set HOME and point ``defaults`` at a planted plist.
    """
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except (KeyError, AttributeError, OSError):
        return ""


def cutover_probe_env() -> dict[str, str]:
    """Environment for the cutover ``defaults`` read.

    Drops HEARTH_NB_CUTOVER, PATH, PYTHONPATH, HOME overrides, and loader
    variables so an Application Support ``.env`` cannot steer the decision.
    """
    env: dict[str, str] = {"PATH": CUTOVER_PROBE_PATH}
    home = _account_home()
    if home:
        env["HOME"] = home
    for key in ("USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL"):
        value = os.environ.get(key, "").strip()
        if value:
            env[key] = value
    env.pop(CUTOVER_ENV_VAR, None)
    return env


def nb_cutover_enabled() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        proc = subprocess.run(
            [DEFAULTS_BIN, "read", HEARTH_APP_BUNDLE_ID, CUTOVER_DEFAULTS_KEY],
            capture_output=True,
            text=True,
            check=False,
            env=cutover_probe_env(),
        )
    except OSError:
        return False
    if proc.returncode != 0:
        return False
    return _truthy(proc.stdout.strip())


class MissingTelegramToken(RuntimeError):
    """No Telegram token source is configured.

    This is not a crash. ``python -m hearth_nb telegram`` exits 0 after printing
    the message. The ``com.hearth.nb`` LaunchAgent restarts only a non-zero
    exit, so this does not hot-loop under KeepAlive.
    """


def missing_telegram_token_message() -> str:
    """Refusal text. It names no token value."""
    from hearth_nb.telegram_token_source import test_daemon_mode

    if test_daemon_mode():
        return "hearth-nb expected a test Telegram token source but none is configured."
    if nb_cutover_enabled():
        return (
            "No Telegram bot token configured. Paste it in the Hearth setup wizard "
            "or install the token vault under ~/Library/Application Support/Hearth/secrets/."
        )
    return (
        "hearth-nb is not allowed to use the production Telegram bot until cutover. "
        "Configure a test bot under ~/.hearth/test-bot.env."
    )


def assert_resolved_source_allowed(home: Path | None = None) -> None:
    """Block production sources without cutover.

    An explicit token file is not a test token because an env label says so.
    It is allowed only when getMe's id and username match an allowed test bot.
    No source at all is a refusal, same as the running agent: bootstrap must
    not install a LaunchAgent that will then exit.
    """
    ref = resolve_nb_telegram_token_source(home)
    if ref is None:
        raise MissingTelegramToken(missing_telegram_token_message())
    if explicit_token_file_needs_getme_proof(ref):
        from hearth_nb.test_bot_token import verify_test_bot_token

        verify_test_bot_token(load_token_for_source(ref, home))
        return
    if ref.kind == TokenSourceKind.PRODUCTION and not production_caller_opted_in():
        raise RuntimeError(
            "hearth-nb refuses the production Telegram token unless this process is "
            "LaunchAgent com.hearth.nb or HEARTH_NB_PRODUCTION_TOKEN is set."
        )
    if nb_cutover_enabled():
        return
    if ref.kind == TokenSourceKind.PRODUCTION:
        raise RuntimeError(
            "hearth-nb refuses the production Telegram token source "
            f"{ref.identifier} until cutover "
            f"({CUTOVER_DEFAULTS_KEY} in {HEARTH_APP_BUNDLE_ID}; {CUTOVER_ENV_VAR} in .env is ignored)."
        )


def assert_nb_may_use_telegram_source(home: Path | None = None) -> None:
    assert_resolved_source_allowed(home)


def _restore_env(name: str, previous: str | None) -> None:
    if previous is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous


def assert_nb_bootstrap_allowed(home: Path | None = None) -> None:
    """Allow install when the production LaunchAgent would be allowed to run.

    Bootstrap is not itself ``com.hearth.nb``. Evaluate that identity and do not
    read token bytes. Cutover on with a production vault and no test token is
    the normal production setup, so it must succeed.
    """
    home_path = home if home is not None else Path.home()
    previous_label = os.environ.get(LAUNCH_AGENT_LABEL_ENV)
    previous_optin = os.environ.get(PRODUCTION_OPT_IN_ENV)
    os.environ[LAUNCH_AGENT_LABEL_ENV] = PROD_LAUNCH_AGENT_LABEL
    os.environ.pop(PRODUCTION_OPT_IN_ENV, None)
    try:
        ref = resolve_nb_telegram_token_source(home_path)
    finally:
        _restore_env(LAUNCH_AGENT_LABEL_ENV, previous_label)
        _restore_env(PRODUCTION_OPT_IN_ENV, previous_optin)
    if ref is None:
        raise MissingTelegramToken(missing_telegram_token_message())
    if explicit_token_file_needs_getme_proof(ref):
        return
    if ref.kind == TokenSourceKind.PRODUCTION and not nb_cutover_enabled():
        raise RuntimeError(
            "hearth-nb refuses the production Telegram token source "
            f"{ref.identifier} until cutover "
            f"({CUTOVER_DEFAULTS_KEY} in {HEARTH_APP_BUNDLE_ID}; {CUTOVER_ENV_VAR} in .env is ignored)."
        )
