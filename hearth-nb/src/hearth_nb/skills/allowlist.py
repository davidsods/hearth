"""Fail-closed skill ids (strict bundled allow-list)."""

from __future__ import annotations

import re

from nanobot.agent.skill_metadata import BUILTIN_SKILLS_DIR

ALLOWED_BUNDLED_SKILLS = frozenset({"summarize"})
_SKILL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def validate_skill_id(skill_id: str) -> str:
    cleaned = skill_id.strip().lower()
    if not _SKILL_ID_RE.match(cleaned):
        raise ValueError("Skill id must be lowercase letters, digits, and hyphens.")
    return cleaned


def is_unknown_bundled_builtin(skill_id: str) -> bool:
    try:
        sid = validate_skill_id(skill_id)
    except ValueError:
        return False
    return (
        sid not in ALLOWED_BUNDLED_SKILLS
        and BUILTIN_SKILLS_DIR.is_dir()
        and (BUILTIN_SKILLS_DIR / sid).is_dir()
    )


def assert_skill_allowlisted(skill_id: str) -> str:
    if is_unknown_bundled_builtin(skill_id):
        raise ValueError(f"Skill {validate_skill_id(skill_id)!r} is not on the bundled allow-list.")
    return validate_skill_id(skill_id)


def assert_custom_skill_may_be_proposed(skill_id: str) -> str:
    sid = assert_skill_allowlisted(skill_id)
    if sid in ALLOWED_BUNDLED_SKILLS:
        raise ValueError(f"Bundled skill {sid!r} cannot be proposed as a custom skill.")
    return sid