"""Skill package format: manifest.json + SKILL.md under a user skills directory."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

_SKILL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def slugify_skill_id(name: str) -> str:
    """Turn a display name into a stable skill id (lowercase, hyphens)."""
    base = name.strip().lower()
    base = re.sub(r"[^a-z0-9]+", "-", base)
    base = base.strip("-")
    if not base:
        raise ValueError("Skill name must produce a non-empty id")
    if len(base) > 63:
        base = base[:63].rstrip("-")
    if not _SKILL_ID_RE.match(base):
        raise ValueError(f"Invalid skill id derived from name: {base!r}")
    return base


def validate_skill_id(skill_id: str) -> str:
    cleaned = skill_id.strip().lower()
    if not _SKILL_ID_RE.match(cleaned):
        raise ValueError(
            "Skill id must be lowercase letters, digits, and hyphens (1–63 chars)."
        )
    return cleaned


@dataclass(frozen=True)
class SkillPackage:
    """On-disk skill package layout."""

    skill_id: str
    name: str
    description: str
    instructions_md: str
    version: str = "1"

    def manifest_dict(self) -> dict[str, object]:
        return {
            "id": self.skill_id,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "format": "hearth-skill-v1",
        }


def skill_package_dir(skills_root: Path, skill_id: str) -> Path:
    return skills_root / validate_skill_id(skill_id)


def write_skill_package(skills_root: Path, package: SkillPackage) -> Path:
    """Materialize an enabled skill under ``skills_root/<id>/``."""
    skills_root.mkdir(parents=True, exist_ok=True)
    dest = skill_package_dir(skills_root, package.skill_id)
    dest.mkdir(parents=True, exist_ok=True)
    manifest_path = dest / "manifest.json"
    skill_md_path = dest / "SKILL.md"
    manifest_path.write_text(
        json.dumps(package.manifest_dict(), indent=2) + "\n",
        encoding="utf-8",
    )
    skill_body = (
        f"# {package.name}\n\n"
        f"{package.description.strip()}\n\n"
        f"## Instructions\n\n"
        f"{package.instructions_md.strip()}\n"
    )
    skill_md_path.write_text(skill_body, encoding="utf-8")
    return dest


def parse_skill_package(skills_root: Path, skill_id: str) -> SkillPackage | None:
    """Load a skill package from disk; return None if missing or invalid."""
    dest = skill_package_dir(skills_root, skill_id)
    manifest_path = dest / "manifest.json"
    skill_md_path = dest / "SKILL.md"
    if not manifest_path.is_file() or not skill_md_path.is_file():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        instructions = skill_md_path.read_text(encoding="utf-8")
        # Strip generated header when present; keep full body for invoke if not structured.
        instructions_md = _extract_instructions_section(instructions) or instructions.strip()
        return SkillPackage(
            skill_id=validate_skill_id(str(raw.get("id", skill_id))),
            name=str(raw.get("name", skill_id)),
            description=str(raw.get("description", "")),
            instructions_md=instructions_md,
            version=str(raw.get("version", "1")),
        )
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _extract_instructions_section(skill_md: str) -> str | None:
    marker = "## Instructions"
    idx = skill_md.find(marker)
    if idx < 0:
        return None
    return skill_md[idx + len(marker) :].strip()