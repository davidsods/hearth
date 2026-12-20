"""HEA-330: resolve-and-contain every research fixture runtime path at startup.

One test per HEA-320 round-6 finding. All paths are synthetic tmp_path
directories; production locations are monkeypatched, never real.
"""

from __future__ import annotations

import dataclasses
import os
import sys
from pathlib import Path

import pytest

from hearth_nb.research_fixture import RESEARCH_FIXTURE_ENV

_MARKER = "HEARTH_NB_TEST_DAEMON"


class _Lane:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp_path.resolve()
        self.scratch = self.tmp / "lane" / "data"
        self.scratch.mkdir(parents=True)
        (self.scratch / "nb").mkdir()
        self.outside = self.tmp / "outside-prod"
        (self.outside / "nb").mkdir(parents=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv(_MARKER, "1")
        monkeypatch.setenv(RESEARCH_FIXTURE_ENV, "1")
        monkeypatch.setenv("HEARTH_DATA_DIR", str(self.scratch))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
        for key in (
            "HEARTH_HEARTH_DB", "HEARTH_EGRESS_LOG", "HEARTH_NB_TOKEN_FILE",
            "HEARTH_LAUNCH_AGENT_LABEL", "HEARTH_NB_PRODUCTION_TOKEN",
        ):
            monkeypatch.delenv(key, raising=False)
        # Synthetic "production": the fake home's Application Support Hearth.
        self.prod = self.home / "Library" / "Application Support" / "Hearth"
        (self.prod / "nb").mkdir(parents=True)
        from hearth_nb.settings import reload_settings

        reload_settings()


@pytest.fixture
def lane(tmp_path, monkeypatch):
    item = _Lane(tmp_path, monkeypatch)
    yield item
    from hearth_nb.settings import reload_settings

    reload_settings()


def test_traces_db_symlink_into_prod_refuses_start(lane):
    from hearth_nb.app import load_settings

    prod_traces = lane.prod / "traces.db"
    prod_traces.write_bytes(b"")
    (lane.scratch / "traces.db").symlink_to(prod_traces)
    with pytest.raises(ValueError, match="traces.db"):
        load_settings()
    assert prod_traces.read_bytes() == b""


def test_traces_db_symlink_outside_scratch_refuses_start(lane):
    from hearth_nb.app import load_settings

    target = lane.outside / "traces.db"
    target.write_bytes(b"")
    (lane.scratch / "traces.db").symlink_to(target)
    with pytest.raises(ValueError, match="traces.db resolves to .*outside the scratch data dir"):
        load_settings()


def test_tilde_explicit_settings_path_validates_and_uses_same_path(lane, monkeypatch):
    from hearth_nb.app import bootstrap_hearth_nb, load_settings

    # Expanded form (~ -> HOME) is safe scratch; the literal "~" entry under cwd
    # points into synthetic production.
    safe = lane.home / "lane-data"
    (safe / "nb").mkdir(parents=True)
    cwd = lane.tmp / "cwd"
    cwd.mkdir()
    (cwd / "~").symlink_to(lane.prod, target_is_directory=True)
    monkeypatch.chdir(cwd)

    safe_settings = dataclasses.replace(load_settings(), data_dir=Path("~/lane-data"))
    settings, _config = bootstrap_hearth_nb(safe_settings)
    assert settings.data_dir == safe.resolve()
    assert not (lane.prod / "nb" / "nb").exists()

    # And the reverse: expanded form in production is refused even if the
    # literal cwd entry would be harmless.
    prod_settings = dataclasses.replace(load_settings(), data_dir=Path("~/Library/Application Support/Hearth"))
    with pytest.raises(ValueError, match="production Application Support Hearth"):
        bootstrap_hearth_nb(prod_settings)


def test_tilde_env_data_dir_is_pinned_to_resolved_path(lane, monkeypatch):
    from hearth_nb.app import load_settings

    safe = lane.home / "lane-data"
    safe.mkdir()
    monkeypatch.setenv("HEARTH_DATA_DIR", "~/lane-data")
    settings = load_settings()
    assert settings.data_dir == safe.resolve()
    assert os.environ["HEARTH_DATA_DIR"] == str(safe.resolve())


def test_nb_skills_symlink_outside_scratch_refuses_start(lane):
    from hearth_nb.app import load_settings

    target = lane.outside / "skills"
    target.mkdir()
    (lane.scratch / "nb" / "skills").symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="nb/skills resolves to .*outside the scratch data dir"):
        load_settings()


def test_egress_log_symlink_into_prod_refuses_start(lane, monkeypatch):
    from hearth_nb.app import load_settings

    prod_log = lane.prod / "egress.jsonl"
    prod_log.write_text("")
    link = lane.scratch.parent / "egress.jsonl"
    link.symlink_to(prod_log)
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(link))
    with pytest.raises(ValueError, match="HEARTH_EGRESS_LOG"):
        load_settings()
    assert prod_log.read_text() == ""


def test_egress_log_beside_data_dir_in_scratch_is_allowed_and_pinned(lane, monkeypatch):
    from hearth_nb.app import load_settings

    log = lane.scratch.parent / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    load_settings()
    assert os.environ["HEARTH_EGRESS_LOG"] == str(log)


def test_token_symlink_to_prod_refused_before_token_lookup(lane, monkeypatch):
    import asyncio

    from hearth_nb.channels import telegram

    prod_token = lane.prod / "secrets" / "telegram-bot-token"
    prod_token.parent.mkdir(parents=True)
    prod_token.write_text("synthetic-not-a-real-token")
    vault = lane.home / ".hearth" / "nb-test" / "secrets" / "telegram-bot-token"
    vault.parent.mkdir(parents=True)
    vault.symlink_to(prod_token)

    from hearth_nb import telegram_token_source as tts

    calls: list[str] = []
    real = tts.resolve_nb_telegram_token_source

    def spy(*a, **k):
        if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
            from hearth_nb.research_fixture import check_research_fixture_before_token_lookup

            try:
                check_research_fixture_before_token_lookup()
            except ValueError:
                calls.append("checked-first")
                raise
        calls.append("token")
        return real(*a, **k)

    monkeypatch.setattr(tts, "resolve_nb_telegram_token_source", spy)
    with pytest.raises(ValueError, match="production Application Support Hearth"):
        asyncio.run(telegram.run_telegram_bot())
    assert "token" not in calls


def test_explicit_token_file_symlink_elsewhere_refused(lane, monkeypatch):
    from hearth_nb.app import load_settings

    target = lane.outside / "token"
    target.write_text("synthetic")
    link_dir = lane.tmp / "tokens"
    link_dir.mkdir()
    link = link_dir / "token"
    link.symlink_to(target)
    monkeypatch.setenv("HEARTH_NB_TOKEN_FILE", str(link))
    with pytest.raises(ValueError, match="redirected by a symlink"):
        load_settings()


def test_clean_scratch_lane_starts(lane):
    from hearth_nb.app import load_settings

    assert load_settings().data_dir == lane.scratch


def test_eval_harness_layout_with_system_temp_egress_log_starts(lane, monkeypatch, tmp_path_factory):
    import tempfile

    from hearth_nb.app import load_settings

    fd, name = tempfile.mkstemp(prefix="hearth-nb-eval-egress-", suffix=".jsonl")
    os.close(fd)
    try:
        monkeypatch.setenv("HEARTH_EGRESS_LOG", name)
        load_settings()
        assert os.environ["HEARTH_EGRESS_LOG"] == str(Path(name).resolve())
    finally:
        os.unlink(name)


def test_symlinked_token_parent_dir_refused(lane, monkeypatch):
    from hearth_nb.app import load_settings

    target = lane.outside / "tokens"
    target.mkdir()
    (target / "token").write_text("synthetic")
    link_dir = lane.tmp / "token-dir"
    link_dir.symlink_to(target, target_is_directory=True)
    monkeypatch.setenv("HEARTH_NB_TOKEN_FILE", str(link_dir / "token"))
    with pytest.raises(ValueError, match="redirected by a symlink"):
        load_settings()


def test_symlinked_data_dir_refused(lane, monkeypatch):
    from hearth_nb.app import load_settings

    link = lane.tmp / "data-link"
    link.symlink_to(lane.outside, target_is_directory=True)
    monkeypatch.setenv("HEARTH_DATA_DIR", str(link))
    with pytest.raises(ValueError, match="HEARTH_DATA_DIR .* symlink"):
        load_settings()


def test_traces_db_swapped_to_symlink_after_startup_refused_on_use(lane):
    from hearth_nb.app import load_settings
    from hearth_nb.tracing import TraceStore

    settings = load_settings()
    target = lane.outside / "traces.db"
    target.write_bytes(b"")
    (settings.data_dir / "traces.db").symlink_to(target)
    with pytest.raises(ValueError, match="traces.db .* now resolves to"):
        TraceStore(settings.data_dir / "traces.db")
    assert target.read_bytes() == b""


def test_cli_entry_checks_containment_before_token_source_guard(lane, monkeypatch):
    import sys

    from hearth_nb import __main__ as nb_main
    from hearth_nb import cutover

    prod_token = lane.prod / "secrets" / "telegram-bot-token"
    prod_token.parent.mkdir(parents=True)
    prod_token.write_text("synthetic-not-a-real-token")
    vault = lane.home / ".hearth" / "nb-test" / "secrets" / "telegram-bot-token"
    vault.parent.mkdir(parents=True)
    vault.symlink_to(prod_token)
    from hearth_nb import telegram_token_source as tts

    calls: list[str] = []
    monkeypatch.setattr(tts, "_token_file_configured", lambda path: calls.append("stat") or False)
    monkeypatch.setattr(sys, "argv", ["hearth_nb", "telegram"])
    with pytest.raises((ValueError, SystemExit)):
        nb_main.main()
    assert calls == []


def test_get_tracing_rechecks_traces_db_swapped_after_startup(lane):
    from hearth_nb import tracing
    from hearth_nb.app import load_settings

    settings = load_settings()
    target = lane.outside / "traces.db"
    target.write_bytes(b"")
    (settings.data_dir / "traces.db").symlink_to(target)
    with pytest.raises(ValueError, match="traces.db .* now resolves to"):
        tracing.get_tracing(settings)
    assert target.read_bytes() == b""


def test_explicit_token_file_outside_scratch_and_temp_refused(lane, monkeypatch):
    from hearth_nb.app import load_settings

    fake_temp = lane.tmp / "systemp"
    fake_temp.mkdir()
    monkeypatch.setattr("hearth_nb.research_fixture._temp_root", lambda: fake_temp)
    outside_home = lane.home / "elsewhere"
    outside_home.mkdir()
    token = outside_home / "token"
    token.write_text("synthetic")
    monkeypatch.setenv("HEARTH_NB_TOKEN_FILE", str(token))
    with pytest.raises(ValueError, match="HEARTH_NB_TOKEN_FILE resolves to .* outside the scratch data dir"):
        load_settings()


def test_token_read_rechecks_symlink_swapped_after_startup(lane):
    from hearth_nb.app import load_settings
    from hearth_nb.telegram_token_vault import read_token_file

    vault = lane.home / ".hearth" / "nb-test" / "secrets" / "telegram-bot-token"
    vault.parent.mkdir(parents=True)
    vault.write_text("synthetic-test")
    load_settings()
    prod_token = lane.prod / "secrets" / "telegram-bot-token"
    prod_token.parent.mkdir(parents=True)
    prod_token.write_text("synthetic-prod")
    vault.unlink()
    vault.symlink_to(prod_token)
    with pytest.raises(ValueError, match="Telegram token file .* now resolves to"):
        read_token_file(vault)


def test_dotdot_after_symlinked_parent_refused(lane, monkeypatch):
    from hearth_nb.app import load_settings

    # Lexically "outside-prod/link/../data" collapses to "outside-prod/data",
    # but resolving follows the symlink first and lands elsewhere.
    real = lane.tmp / "real" / "sub"
    real.mkdir(parents=True)
    (lane.outside / "data").mkdir()
    (lane.outside / "link").symlink_to(real, target_is_directory=True)
    monkeypatch.setenv("HEARTH_DATA_DIR", str(lane.outside / "link" / ".." / "data"))
    with pytest.raises(ValueError, match="contains a '..' segment"):
        load_settings()


def test_dotdot_in_egress_log_refused(lane, monkeypatch):
    from hearth_nb.app import load_settings

    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(lane.scratch / "nb" / ".." / "egress.jsonl"))
    with pytest.raises(ValueError, match="contains a '..' segment"):
        load_settings()


def test_bootstrap_guard_does_not_import_research_fixture_without_fixture(tmp_path):
    import subprocess
    import sys

    src = Path(__file__).resolve().parents[1] / "src"
    code = (
        "import sys, runpy\n"
        "try:\n    runpy.run_module('hearth_nb.bootstrap_guard', run_name='__main__')\n"
        "except SystemExit:\n    pass\n"
        "print('hearth_nb.research_fixture' in sys.modules, 'pydantic' in sys.modules)\n"
    )
    env = {k: v for k, v in os.environ.items() if k != RESEARCH_FIXTURE_ENV}
    env.update(PYTHONPATH=str(src), HOME=str(tmp_path))
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert out.stdout.split()[-2:] == ["False", "False"], out.stdout + out.stderr


def test_token_lookup_does_not_import_research_fixture_without_fixture(monkeypatch, tmp_path):
    import subprocess
    import sys

    src = Path(__file__).resolve().parents[1] / "src"
    code = (
        "import sys\n"
        "from hearth_nb.telegram_token_source import resolve_nb_telegram_token_source\n"
        "from hearth_nb import telegram_token_vault as v\n"
        "try:\n    resolve_nb_telegram_token_source()\n"
        "except Exception:\n    pass\n"
        "v.read_token_file(__import__('pathlib').Path('missing'))\n"
        "print('hearth_nb.research_fixture' in sys.modules, 'pydantic' in sys.modules)\n"
    )
    env = {k: v for k, v in os.environ.items() if k != RESEARCH_FIXTURE_ENV}
    env.update(PYTHONPATH=str(src), HOME=str(tmp_path))
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert out.stdout.split()[-2:] == ["False", "False"], out.stdout + out.stderr


def test_research_eval_main_sets_fixture_flag_before_egress_logging(monkeypatch):
    pytest.importorskip("hearth_nb_dev")
    from hearth_nb_dev.eval import __main__ as ev

    order: list[str] = []
    monkeypatch.setattr(ev, "_maybe_enable_research_eval", lambda raw: order.append("flag"))
    monkeypatch.setattr(ev, "install_nb_eval_runtime", lambda: order.append("logging"))
    monkeypatch.setattr(ev, "_maybe_enable_everyday_eval", lambda raw: None)
    monkeypatch.setattr(sys, "argv", ["eval", "capture"])
    import hearth_nb_dev.eval.capture as cap

    monkeypatch.setattr(cap, "run_capture", lambda raw: 0)
    with pytest.raises(SystemExit):
        ev.main()
    assert order == ["flag", "logging"]
