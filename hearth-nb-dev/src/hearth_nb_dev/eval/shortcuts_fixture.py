"""Hermetic fake ``shortcuts`` CLI for HEA-86 nb eval rows."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from hearth_nb.tools import shortcuts as shortcuts_mod


class _EvalShortcutsRunner:
    def __init__(self, meta: Mapping[str, Any]) -> None:
        self._meta = meta
        self.list_body = str(
            meta.get("shortcuts_eval_list")
            or (
                "Hearth Test\t11111111-1111-1111-1111-111111111111\n"
                "Lights On\t22222222-2222-2222-2222-222222222222\n"
            )
        )
        self.runs: list[list[str]] = []
        self._hang = bool(meta.get("shortcuts_eval_hang_on_run"))

    def invoke(self, argv: list[str], *, timeout: float) -> tuple[int, str, str]:
        del timeout
        if argv[:1] == ["list"]:
            return 0, self.list_body, ""
        if argv[:1] == ["run"]:
            self.runs.append(list(argv))
            if self._hang:
                raise TimeoutError("shortcuts CLI timed out after 60s")
            ident = argv[1] if len(argv) > 1 else ""
            return 0, f"ran:{ident}", ""
        return 127, "", f"unexpected argv {argv!r}"


_RUNNER: _EvalShortcutsRunner | None = None


def apply_shortcuts_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta or not meta.get("shortcuts_eval_fixture"):
        return False
    global _RUNNER
    _RUNNER = _EvalShortcutsRunner(meta)
    shortcuts_mod.set_shortcuts_runner_for_tests(_RUNNER)
    return True


def clear_shortcuts_eval_fixture() -> None:
    global _RUNNER
    _RUNNER = None
    shortcuts_mod.set_shortcuts_runner_for_tests(None)


def shortcuts_eval_run_count() -> int:
    if _RUNNER is None:
        return 0
    return len(_RUNNER.runs)