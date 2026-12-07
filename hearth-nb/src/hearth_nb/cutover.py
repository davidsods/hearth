"""Block hearth-nb from production Telegram token until explicit cutover."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from hearth_nb.telegram_token_source import (
    TokenSourceKind,
    locate_production_token_source,
    resolve_nb_telegram_token_source,
)

HEARTH_APP_BUNDLE_ID = "com.hearth.app"
CUTOVER_DEFAULTS_KEY = "hearthNbCutoverEnabled"
CUTOVER_ENV_VAR = "HEARTH_NB_CUTOVER"


def _truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def nb_cutover_enabled() -> bool:
    if _truthy(os.environ.get(CUTOVER_ENV_VAR, "")):
        return True
    if sys.platform != "darwin":
        return False
    try:
        proc = subprocess.run(
            ["defaults", "read", HEARTH_APP_BUNDLE_ID, CUTOVER_DEFAULTS_KEY],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    if proc.returncode != 0:
        return False
    return _truthy(proc.stdout.strip())


def _test_daemon_mode() -> bool:
    return _truthy(os.environ.get("HEARTH_NB_TEST_DAEMON", ""))


def assert_nb_may_use_telegram_source(home: Path | None = None) -> None:
    """Refuse production token *sources* until cutover (identifiers only, no secret reads)."""
    if nb_cutover_enabled() or _test_daemon_mode():
        return
    prod = locate_production_token_source(home)
    if prod is not None:
        raise RuntimeError(
            "hearth-nb refuses the production Telegram token source "
            f"{prod.identifier} until cutover "
            f"({CUTOVER_ENV_VAR}=1 or {CUTOVER_DEFAULTS_KEY} in {HEARTH_APP_BUNDLE_ID})."
        )


def assert_nb_bootstrap_allowed(home: Path | None = None) -> None:
    assert_nb_may_use_telegram_source(home)


def assert_resolved_source_allowed(home: Path | None = None) -> None:
    """After resolving which source nb would use, enforce cutover for production."""
    if nb_cutover_enabled() or _test_daemon_mode():
        return
    ref = resolve_nb_telegram_token_source(home)
    if ref is not None and ref.kind == TokenSourceKind.PRODUCTION:
        raise RuntimeError(
            "hearth-nb refuses the production Telegram token source "
            f"{ref.identifier} until cutover "
            f"({CUTOVER_ENV_VAR}=1 or {CUTOVER_DEFAULTS_KEY} in {HEARTH_APP_BUNDLE_ID})."
        )