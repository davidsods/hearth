"""HEA-330: resolve-and-contain every research fixture runtime path at startup.

One test per HEA-320 round-6 finding. All paths are synthetic tmp_path
directories; production locations are monkeypatched, never real.
"""

from __future__ import annotations

import dataclasses
import os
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

    calls: list[str] = []
    monkeypatch.setattr(telegram, "_resolve_telegram_token", lambda: calls.append("token") or "x")
    with pytest.raises(ValueError, match="production Application Support Hearth"):
        asyncio.run(telegram.run_telegram_bot())
    assert calls == []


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
