"""Block hearth-nb from production Telegram token until explicit cutover."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from hearth_nb.telegram_token_source import (
    TokenSourceKind,
    resolve_nb_telegram_token_source,
)

HEARTH_APP_BUNDLE_ID = "com.hearth.app"
CUTOVER_DEFAULTS_KEY = "hearthNbCutoverEnabled"
# Intentionally not read from process environment: Application Support `.env` is sourced
# by hearth-nb launch/bootstrap wrappers and must not be able to enable cutover.
CUTOVER_ENV_VAR = "HEARTH_NB_CUTOVER"


def _truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def nb_cutover_enabled() -> bool:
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


def assert_resolved_source_allowed(home: Path | None = None) -> None:
    """Block only when this run's resolved token source is production without cutover."""
    if nb_cutover_enabled():
        return
    ref = resolve_nb_telegram_token_source(home)
    if ref is not None and ref.kind == TokenSourceKind.PRODUCTION:
        raise RuntimeError(
            "hearth-nb refuses the production Telegram token source "
            f"{ref.identifier} until cutover "
            f"({CUTOVER_DEFAULTS_KEY} in {HEARTH_APP_BUNDLE_ID}; {CUTOVER_ENV_VAR} in .env is ignored)."
        )


def assert_nb_may_use_telegram_source(home: Path | None = None) -> None:
    assert_resolved_source_allowed(home)


def assert_nb_bootstrap_allowed(home: Path | None = None) -> None:
    assert_resolved_source_allowed(home)