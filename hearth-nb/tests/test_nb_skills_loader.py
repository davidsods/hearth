"""HEA-148 part 1: bundled allow-list and hermetic SkillsLoader (no network)."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from hearth_nb.skills.allowlist import is_unknown_bundled_builtin
from hearth_nb.skills.loader import ALLOWED_BUNDLED_SKILLS, make_hearth_skills_loader, skills_enabled_from_env


def test_skills_flag_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_SKILLS_ENABLED", raising=False)
    assert skills_enabled_from_env() is False
    monkeypatch.setenv("HEARTH_NB_SKILLS_ENABLED", "1")
    assert skills_enabled_from_env() is True


def test_strict_bundled_allowlist_only(tmp_path: Path) -> None:
    names = {e["name"] for e in make_hearth_skills_loader(tmp_path / "w").list_skills(filter_unavailable=False)}
    assert names <= ALLOWED_BUNDLED_SKILLS
    assert is_unknown_bundled_builtin("github")


def test_skill_loading_makes_no_network_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _blocked(*_a: object, **_k: object) -> None:
        raise AssertionError("skill loading must not open network sockets")

    monkeypatch.setattr(socket, "create_connection", _blocked)
    loader = make_hearth_skills_loader(tmp_path / "w")
    for entry in loader.list_skills(filter_unavailable=False):
        assert loader.load_skill(entry["name"])