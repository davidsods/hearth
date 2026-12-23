"""HEA-272: nb eval reports show the effective nb context size, not the daemon default."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_daemon.config import Settings
from hearth_nb_dev.eval import __main__ as nb_eval_main


def test_wrapped_settings_report_effective_nb_num_ctx(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("HEARTH_OLLAMA_NUM_CTX", "32768")
    settings = nb_eval_main.with_effective_nb_num_ctx(Settings)(data_dir=tmp_path)
    assert settings.ollama_num_ctx == 32768


def test_wrapped_value_is_not_marked_explicit(monkeypatch, tmp_path: Path):
    import hearth_nb.app as nb_app

    monkeypatch.delenv("HEARTH_OLLAMA_NUM_CTX", raising=False)
    monkeypatch.setattr(nb_app, "resolve_num_ctx", lambda: 32768)
    settings = nb_eval_main.with_effective_nb_num_ctx(Settings)(data_dir=tmp_path)
    assert settings.ollama_num_ctx == 32768
    assert "ollama_num_ctx" not in settings.model_fields_set


def test_unresolvable_context_leaves_settings_untouched(monkeypatch, tmp_path: Path):
    import hearth_nb.app as nb_app

    monkeypatch.delenv("HEARTH_OLLAMA_NUM_CTX", raising=False)

    def broken() -> int:
        raise ValueError("bad")

    monkeypatch.setattr(nb_app, "resolve_num_ctx", broken)
    settings = nb_eval_main.with_effective_nb_num_ctx(Settings)(data_dir=tmp_path)
    assert settings.ollama_num_ctx == 4096


def test_daemon_eval_runs_with_wrapped_settings_and_restores_it(monkeypatch, tmp_path: Path):
    import hearth_daemon.eval.__main__ as daemon_eval

    monkeypatch.setenv("HEARTH_OLLAMA_NUM_CTX", "32768")
    original = daemon_eval.Settings
    seen: dict[str, object] = {}

    def fake_main(args):
        seen["args"] = args
        seen["num_ctx"] = daemon_eval.Settings(data_dir=tmp_path).ollama_num_ctx

    monkeypatch.setattr(daemon_eval, "main", fake_main)
    nb_eval_main._run_daemon_eval(["--mode", "mock"])
    assert seen == {"args": ["--mode", "mock"], "num_ctx": 32768}
    assert daemon_eval.Settings is original


def test_settings_restored_when_eval_raises(monkeypatch):
    import hearth_daemon.eval.__main__ as daemon_eval

    original = daemon_eval.Settings

    def boom(args):
        raise RuntimeError("eval failed")

    monkeypatch.setattr(daemon_eval, "main", boom)
    with pytest.raises(RuntimeError):
        nb_eval_main._run_daemon_eval([])
    assert daemon_eval.Settings is original
