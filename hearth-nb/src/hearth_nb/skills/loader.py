"""Nanobot SkillsLoader (MIT nanobot-ai 0.4.2) with Hearth bundled-skill allow-list."""

from __future__ import annotations

import os
from pathlib import Path

from nanobot.agent.skill_metadata import BUILTIN_SKILLS_DIR
from nanobot.agent.skills import SkillsLoader

HEARTH_NB_SKILLS_ENABLED_ENV = "HEARTH_NB_SKILLS_ENABLED"
ALLOWED_BUNDLED_SKILLS: frozenset[str] = frozenset({"summarize"})
BLOCKED_BUNDLED_SKILLS: frozenset[str] = frozenset({
    "skill-creator",
    "clawhub",
    "github",
    "tmux",
    "image-generation",
    "weather",
})


def skills_enabled_from_env() -> bool:
    raw = os.environ.get(HEARTH_NB_SKILLS_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


class HearthSkillsLoader(SkillsLoader):
    """Refuse ClawHub / workspace install aliases (remote hub off)."""

    def _skill_aliases(self) -> dict[str, str]:
        return {}


def make_hearth_skills_loader(workspace: Path) -> HearthSkillsLoader:
    disabled = set(BLOCKED_BUNDLED_SKILLS)
    if BUILTIN_SKILLS_DIR.is_dir():
        disabled.update(
            name
            for name in (p.name for p in BUILTIN_SKILLS_DIR.iterdir() if p.is_dir())
            if name not in ALLOWED_BUNDLED_SKILLS
        )
    return HearthSkillsLoader(
        workspace,
        builtin_skills_dir=BUILTIN_SKILLS_DIR,
        disabled_skills=disabled,
    )
