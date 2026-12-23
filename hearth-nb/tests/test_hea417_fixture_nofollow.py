"""HEA-417: a path swapped for a symlink after startup is refused at the open itself."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from test_hea330_research_fixture_containment import lane  # noqa: F401

from hearth_nb import research_fixture


@pytest.fixture
def pinned(lane):  # noqa: F811
    from hearth_nb.app import load_settings

    load_settings()  # pins the lane's validated paths
    return lane


def _swap_for_symlink(path: Path, target: Path) -> None:
    path.unlink(missing_ok=True)
    path.symlink_to(target)


def _swap_after_recheck(monkeypatch, path: Path, target: Path) -> None:
    """Let the on-use re-resolve pass, then swap: the window HEA-417 closes."""
    original = research_fixture.recheck_research_fixture_path

    def recheck_then_swap(checked: Path, *, label: str) -> None:
        original(checked, label=label)
        _swap_for_symlink(path, target)

    monkeypatch.setattr(research_fixture, "recheck_research_fixture_path", recheck_then_swap)


def test_traces_db_swapped_after_recheck_is_refused(pinned, monkeypatch):
    from hearth_nb.tracing import TraceStore

    outside = pinned.outside / "traces.db"
    outside.write_bytes(b"")
    path = pinned.scratch / "traces.db"
    path.write_bytes(b"")
    _swap_after_recheck(monkeypatch, path, outside)
    with pytest.raises(ValueError, match="traces.db"):
        TraceStore(path)
    assert outside.read_bytes() == b""


def test_token_file_swapped_after_recheck_is_refused(pinned, monkeypatch):
    from hearth_nb.telegram_token_vault import read_token_file

    outside = pinned.outside / "token"
    outside.write_text("prod-token\n", encoding="utf-8")
    path = pinned.scratch / "token"
    path.write_text("lane-token\n", encoding="utf-8")
    _swap_after_recheck(monkeypatch, path, outside)
    with pytest.raises(ValueError, match="Telegram token file"):
        read_token_file(path)


def test_env_token_file_swapped_after_recheck_is_refused(pinned, monkeypatch):
    from hearth_nb.telegram_token_vault import extract_token_from_env_file

    outside = pinned.outside / ".env"
    outside.write_text("HEARTH_TELEGRAM_BOT_TOKEN=prod\n", encoding="utf-8")
    path = pinned.scratch / ".env"
    path.write_text("HEARTH_TELEGRAM_BOT_TOKEN=lane\n", encoding="utf-8")
    _swap_after_recheck(monkeypatch, path, outside)
    with pytest.raises(ValueError, match="Telegram token file"):
        extract_token_from_env_file(path)


def test_egress_log_swapped_is_refused_and_target_untouched(pinned):
    from hearth_nb.egress_logger import _append_handle

    outside = pinned.outside / "egress.jsonl"
    outside.write_text("keep\n", encoding="utf-8")
    path = pinned.scratch / "egress.jsonl"
    _swap_for_symlink(path, outside)
    with pytest.raises(ValueError, match="egress log"):
        _append_handle(path)
    assert outside.read_text(encoding="utf-8") == "keep\n"


def test_skill_files_swapped_are_refused(pinned):
    from hearth_nb.skills.registry import compute_skill_package_hash, write_skill_package, SkillPackage

    package = pinned.scratch / "nb" / "skills" / "demo"
    package.mkdir(parents=True)
    outside = pinned.outside / "SKILL.md"
    outside.write_text("outside\n", encoding="utf-8")
    _swap_for_symlink(package / "SKILL.md", outside)
    with pytest.raises(ValueError, match="nb/skills"):
        compute_skill_package_hash(package)
    (package / "SKILL.md").unlink()
    _swap_for_symlink(package / "SKILL.md", outside)
    with pytest.raises(ValueError, match="nb/skills"):
        write_skill_package(pinned.scratch / "nb" / "skills", SkillPackage("demo", "Demo", "d", "text"))
    assert outside.read_text(encoding="utf-8") == "outside\n"


def test_unswapped_paths_work_normally_in_the_lane(pinned):
    from hearth_nb.egress_logger import _append_handle
    from hearth_nb.telegram_token_vault import read_token_file

    token = pinned.scratch / "token"
    token.write_text("lane-token\n", encoding="utf-8")
    assert read_token_file(token) == "lane-token"
    log = pinned.scratch / "egress.jsonl"
    with _append_handle(log) as handle:
        handle.write("x\n")
    assert log.read_text(encoding="utf-8") == "x\n"


def test_no_fixture_configured_behaves_as_before(tmp_path, monkeypatch):
    from hearth_nb.egress_logger import _append_handle
    from hearth_nb.telegram_token_vault import read_token_file

    monkeypatch.delenv(research_fixture.RESEARCH_FIXTURE_ENV, raising=False)
    real = tmp_path / "real.txt"
    real.write_text("tok\n", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    assert read_token_file(link) == "tok"  # symlinks stay fine outside a fixture lane
    with _append_handle(link) as handle:
        handle.write("more\n")
    assert real.read_text(encoding="utf-8").endswith("more\n")
    assert os.path.islink(link)
