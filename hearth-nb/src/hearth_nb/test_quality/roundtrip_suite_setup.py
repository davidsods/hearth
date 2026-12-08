"""Round-trip harness suite hooks (test-bot lane data only)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import yaml

from hearth_daemon.telegram_roundtrip import RoundtripUsage, resolve_cases_path

_SUITE_SETUP_RESET_GROCERIES = "reset_groceries_list"
_SUITE_SETUP_HOOKS = frozenset({_SUITE_SETUP_RESET_GROCERIES})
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


def suite_setup_from_yaml(case_path: Path) -> str | None:
    raw = yaml.safe_load(case_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return None
    setup = raw.get("suite_setup")
    if setup is None:
        return None
    if not isinstance(setup, str) or not setup.strip():
        raise RoundtripUsage(f"{case_path.name} suite_setup must be a non-empty string.")
    name = setup.strip()
    if name not in _SUITE_SETUP_HOOKS:
        raise RoundtripUsage(f"{case_path.name} has unknown suite_setup {name!r}.")
    return name


def apply_suite_setup(hook: str, traces_path: Path | None) -> None:
    """Run a one-shot setup against test-bot lane SQLite only."""
    if traces_path is None:
        raise RoundtripUsage(f"suite_setup {hook!r} needs --traces-db or a default test-bot traces path.")
    data_dir = roundtrip_data_dir(traces_path)
    if not is_roundtrip_test_bot_data_dir(data_dir):
        raise RoundtripUsage(
            f"Refusing suite_setup {hook!r} outside a test-bot data dir ({data_dir})."
        )
    if hook == _SUITE_SETUP_RESET_GROCERIES:
        _reset_groceries_list(data_dir / "nb" / "lists.db")


def _reset_groceries_list(lists_db: Path) -> None:
    lists_db.parent.mkdir(parents=True, exist_ok=True)
    try:
        with sqlite3.connect(lists_db) as conn:
            conn.execute("DELETE FROM list_items WHERE list_key = ?", ("groceries",))
            conn.commit()
    except sqlite3.Error:
        return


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
    """Apply ``suite_setup`` from the case YAML before a ``run`` invocation."""
    if "run" not in argv:
        return
    cases_token = _cases_token_from_argv(argv)
    if not cases_token:
        return
    case_path = resolve_cases_path(cases_token)
    hook = suite_setup_from_yaml(case_path)
    if not hook:
        return
    traces_path = _traces_path_from_argv(argv)
    if traces_path is None:
        from hearth_daemon.telegram_roundtrip import default_traces_db

        traces_path = default_traces_db(target=_target_from_argv(argv))
    apply_suite_setup(hook, traces_path)