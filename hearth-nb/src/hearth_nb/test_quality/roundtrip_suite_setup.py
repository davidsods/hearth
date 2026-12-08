"""Round-trip harness suite hooks (test-bot lane data only)."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import yaml

from hearth_daemon.telegram_roundtrip import RoundtripUsage, resolve_cases_path

SUITE_SETUP_RESET_GROCERIES = "reset_groceries_list"
SUITE_SETUP_CLI_FLAG = "--suite-setup"
SUITE_SETUP_ENV_VAR = "HEARTH_RT_SUITE_SETUP"
_SUITE_SETUP_HOOKS = frozenset({SUITE_SETUP_RESET_GROCERIES})
_ROUNDTRIP_TEST_DATA_PARENTS = frozenset({"nb-test", "daemon-test"})


def roundtrip_data_dir(traces_path: Path) -> Path:
    """``HEARTH_DATA_DIR`` root that contains ``traces.db``."""
    return traces_path.expanduser().resolve().parent


def is_roundtrip_test_bot_data_dir(data_dir: Path) -> bool:
    """True for ``~/.hearth/{nb-test,daemon-test}/data``, not production data."""
    resolved = data_dir.expanduser().resolve()
    if resolved.name != "data":
        return False
    return resolved.parent.name in _ROUNDTRIP_TEST_DATA_PARENTS


def normalize_suite_setup(name: str, *, source: str) -> str:
    hook = (name or "").strip()
    if not hook:
        raise RoundtripUsage(f"{source} suite_setup must be a non-empty string.")
    if hook not in _SUITE_SETUP_HOOKS:
        raise RoundtripUsage(f"{source} has unknown suite_setup {hook!r}.")
    return hook


def suite_setup_from_yaml(case_path: Path) -> str | None:
    raw = yaml.safe_load(case_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return None
    setup = raw.get("suite_setup")
    if setup is None:
        return None
    if not isinstance(setup, str):
        raise RoundtripUsage(f"{case_path.name} suite_setup must be a string when set.")
    return normalize_suite_setup(setup, source=case_path.name)


def apply_suite_setup(hook: str, traces_path: Path | None) -> None:
    """Run a one-shot setup against test-bot lane SQLite only."""
    if traces_path is None:
        raise RoundtripUsage(f"suite_setup {hook!r} needs --traces-db or a default test-bot traces path.")
    data_dir = roundtrip_data_dir(traces_path)
    if not is_roundtrip_test_bot_data_dir(data_dir):
        raise RoundtripUsage(
            f"Refusing suite_setup {hook!r} outside a test-bot data dir ({data_dir})."
        )
    if hook == SUITE_SETUP_RESET_GROCERIES:
        from hearth_nb.store.db import resolve_hearth_db_path

        _reset_groceries_list(resolve_hearth_db_path(data_dir))


def _reset_groceries_list(lists_db: Path) -> None:
    lists_db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(lists_db) as conn:
        conn.execute("DELETE FROM list_items WHERE list_key = ?", ("groceries",))
        conn.commit()


def suite_setup_from_argv(argv: list[str]) -> str | None:
    for index, token in enumerate(argv):
        if token == SUITE_SETUP_CLI_FLAG and index + 1 < len(argv):
            return normalize_suite_setup(argv[index + 1], source=SUITE_SETUP_CLI_FLAG)
        if token.startswith(f"{SUITE_SETUP_CLI_FLAG}="):
            return normalize_suite_setup(token.split("=", 1)[1], source=SUITE_SETUP_CLI_FLAG)
    return None


def strip_suite_setup_argv(argv: list[str]) -> list[str]:
    """Remove ``--suite-setup`` tokens so the daemon CLI parser accepts ``argv``."""
    stripped: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == SUITE_SETUP_CLI_FLAG:
            index += 2
            continue
        if token.startswith(f"{SUITE_SETUP_CLI_FLAG}="):
            index += 1
            continue
        stripped.append(token)
        index += 1
    return stripped


def resolve_suite_setup_hook(argv: list[str]) -> str | None:
    """CLI flag, then env, then case YAML ``suite_setup``."""
    cli_hook = suite_setup_from_argv(argv)
    if cli_hook:
        return cli_hook
    env_hook = os.environ.get(SUITE_SETUP_ENV_VAR, "").strip()
    if env_hook:
        return normalize_suite_setup(env_hook, source=SUITE_SETUP_ENV_VAR)
    cases_token = _cases_token_from_argv(argv)
    if not cases_token:
        return None
    return suite_setup_from_yaml(resolve_cases_path(cases_token))


def _traces_path_from_argv(argv: list[str]) -> Path | None:
    for index, token in enumerate(argv):
        if token == "--traces-db" and index + 1 < len(argv):
            return Path(argv[index + 1]).expanduser()
        if token.startswith("--traces-db="):
            return Path(token.split("=", 1)[1]).expanduser()
    return None


def _cases_token_from_argv(argv: list[str]) -> str | None:
    for index, token in enumerate(argv):
        if token == "--cases" and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith("--cases="):
            return token.split("=", 1)[1]
    return None


def _target_from_argv(argv: list[str]) -> str:
    for index, token in enumerate(argv):
        if token == "--target" and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith("--target="):
            return token.split("=", 1)[1]
    return "old"


def maybe_apply_suite_setup_for_run(argv: list[str]) -> None:
    """Apply a suite setup hook before a ``run`` invocation."""
    if "run" not in argv:
        return
    hook = resolve_suite_setup_hook(argv)
    if not hook:
        return
    traces_path = _traces_path_from_argv(argv)
    if traces_path is None:
        from hearth_daemon.telegram_roundtrip import default_traces_db

        traces_path = default_traces_db(target=_target_from_argv(argv))
    apply_suite_setup(hook, traces_path)