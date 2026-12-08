"""Delegate to hearth_daemon.eval with engine=nb (shared harness, HEA-158)."""

from __future__ import annotations

import os
import sys
import tempfile


def _ensure_engine_nb(argv: list[str]) -> list[str]:
    for i, arg in enumerate(argv):
        if arg == "--engine":
            if i + 1 < len(argv):
                argv[i + 1] = "nb"
            return argv
        if arg.startswith("--engine="):
            return [*argv[:i], "--engine=nb", *argv[i + 1 :]]
    return ["--engine", "nb", *argv]


def _dataset_path_from_argv(argv: list[str]) -> str | None:
    for i, arg in enumerate(argv):
        if arg == "--dataset" and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("--dataset="):
            return arg.split("=", 1)[1]
    return None


def _maybe_enable_everyday_eval(argv: list[str]) -> None:
    dataset = _dataset_path_from_argv(argv) or ""
    if any(
        name in dataset
        for name in (
            "reliability-everyday",
            "reliability-telegram-tools",
            "tool-call-accuracy",
        )
    ):
        os.environ.setdefault("HEARTH_NB_EVERYDAY_ENABLED", "1")


def _ensure_nb_eval_egress() -> None:
    os.environ["HEARTH_EGRESS_EVAL_MODE"] = "1"
    if os.environ.get("HEARTH_EGRESS_LOG", "").strip():
        return
    fd, log_name = tempfile.mkstemp(prefix="hearth-nb-eval-egress-", suffix=".jsonl")
    os.close(fd)
    os.environ["HEARTH_EGRESS_LOG"] = log_name


def _ensure_nb_eval_file_search() -> None:
    raw = (os.environ.get("HEARTH_NB_FILE_SEARCH_ENABLED") or "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return
    os.environ.setdefault("HEARTH_NB_FILE_SEARCH_ENABLED", "1")


def install_stub_flag_lifecycle() -> None:
    """Wrap the frozen HearthEvalLifecycle so stub-reminder rows force the flag off."""
    import hearth_daemon.eval.runner as runner
    from hearth_nb.eval.calendar_fixture import (
        apply_calendar_eval_fixture,
        clear_calendar_eval_fixture,
    )
    from hearth_nb.test_quality.case_flags import (
        apply_nb_case_feature_flags,
        restore_nb_case_feature_flags,
    )
    from hearth_nb.test_quality.stub_flags import (
        apply_nb_stub_capability_flags,
        restore_nb_stub_capability_flags,
    )

    if getattr(runner.HearthEvalLifecycle, "_hearth_nb_stub_flag_wrap", False):
        return
    Orig = runner.HearthEvalLifecycle

    class _HearthEvalLifecycle(Orig):  # type: ignore[valid-type,misc]
        _hearth_nb_stub_flag_wrap = True
        _nb_stub_flag_backup: dict[str, str | None] | None = None
        _nb_feature_flag_backup: dict[str, str | None] | None = None
        _nb_calendar_fixture: bool = False

        async def setup(self) -> None:
            await super().setup()
            meta = self.case.metadata if isinstance(self.case.metadata, dict) else {}
            self._nb_stub_flag_backup = apply_nb_stub_capability_flags(meta, self.case.name or "")
            self._nb_feature_flag_backup = apply_nb_case_feature_flags(meta)
            self._nb_calendar_fixture = apply_calendar_eval_fixture(meta)

        async def teardown(self, result: object = None) -> None:
            if self._nb_calendar_fixture:
                clear_calendar_eval_fixture()
                self._nb_calendar_fixture = False
            restore_nb_case_feature_flags(self._nb_feature_flag_backup)
            self._nb_feature_flag_backup = None
            restore_nb_stub_capability_flags(self._nb_stub_flag_backup)
            self._nb_stub_flag_backup = None
            parent = getattr(super(), "teardown", None)
            if parent is not None:
                maybe = parent(result)
                if hasattr(maybe, "__await__"):
                    await maybe  # type: ignore[misc]

    runner.HearthEvalLifecycle = _HearthEvalLifecycle


def main() -> None:
    from hearth_nb.egress import maybe_install_egress_hooks

    _ensure_nb_eval_egress()
    _ensure_nb_eval_file_search()
    maybe_install_egress_hooks()
    install_stub_flag_lifecycle()
    raw = list(sys.argv[1:])
    _maybe_enable_everyday_eval(raw)
    if raw and raw[0] == "capture":
        from hearth_nb.eval.capture import run_capture

        raise SystemExit(run_capture(raw[1:]))
    from hearth_daemon.eval.__main__ import main as daemon_eval_main

    daemon_eval_main(_ensure_engine_nb(raw))


if __name__ == "__main__":
    main()