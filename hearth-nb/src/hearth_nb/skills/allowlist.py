"""Fail-closed skill id policy (bundled allow-list + blocked builtins)."""

from __future__ import annotations

import re

ALLOWED_BUNDLED_SKILLS = frozenset({"summarize"})
BLOCKED_BUNDLED_SKILLS = frozenset({"skill-creator", "clawhub", "github", "tmux", "image-generation", "weather"})
_SKILL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def validate_skill_id(skill_id: str) -> str:
    cleaned = skill_id.strip().lower()
    if not _SKILL_ID_RE.match(cleaned):
        raise ValueError("Skill id must be lowercase letters, digits, and hyphens.")
    return cleaned


def skill_id_allowlisted(skill_id: str) -> bool:
    """True when a skill id may be enabled or invoked (never for blocked bundled names)."""
    try:
        sid = validate_skill_id(skill_id)
    except ValueError:
        return False
    return sid not in BLOCKED_BUNDLED_SKILLS


def assert_skill_allowlisted(skill_id: str) -> str:
    """Raise when ``skill_id`` is not allowlisted; return normalized id otherwise."""
    sid = validate_skill_id(skill_id)
    if sid in BLOCKED_BUNDLED_SKILLS:
        raise ValueError(f"Skill {sid!r} is not allowlisted.")
    return sid

