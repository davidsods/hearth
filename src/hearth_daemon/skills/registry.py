"""SQLite-backed skill registry with draft → enabled lifecycle."""

from __future__ import annotations

import json
import logging
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from hearth_daemon.skills.package import (
    SkillPackage,
    parse_skill_package,
    slugify_skill_id,
    validate_skill_id,
    write_skill_package,
)

if TYPE_CHECKING:
    from hearth_daemon.memory import MemoryStore

logger = logging.getLogger(__name__)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class SkillStatus(str, Enum):
    DRAFT = "draft"
    ENABLED = "enabled"
    DISABLED = "disabled"


@dataclass(frozen=True)
class SkillRecord:
    """One skill row in the registry."""

    skill_id: str
    name: str
    description: str
    status: SkillStatus
    instructions_md: str
    proposed_by: str
    created_at: str
    enabled_at: str | None = None


class SkillRegistry:
    """
    Skills live in SQLite until approved, then materialize under ``skills_root``.

    Draft skills are proposed by the agent; enabling writes ``manifest.json`` + ``SKILL.md``.
    """

    def __init__(self, memory: MemoryStore, skills_root: Path) -> None:
        self._memory = memory
        self.skills_root = Path(skills_root)
        self._ensure_schema()

    def _conn(self):
        return self._memory._conn  # noqa: SLF001 — shared SQLite with memory store

    def _lock(self):
        return self._memory._lock  # noqa: SLF001

    def _ensure_schema(self) -> None:
        with self._lock():
            self._conn().executescript(
                """
                CREATE TABLE IF NOT EXISTS skills (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('draft', 'enabled', 'disabled')),
                    instructions_md TEXT NOT NULL,
                    manifest_json TEXT NOT NULL DEFAULT '{}',
                    proposed_by TEXT NOT NULL DEFAULT 'agent',
                    created_at TEXT NOT NULL,
                    enabled_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_skills_status ON skills (status);
                """
            )
            self._conn().commit()

    def _row_to_record(self, row) -> SkillRecord:
        return SkillRecord(
            skill_id=str(row["id"]),
            name=str(row["name"]),
            description=str(row["description"]),
            status=SkillStatus(str(row["status"])),
            instructions_md=str(row["instructions_md"]),
            proposed_by=str(row["proposed_by"]),
            created_at=str(row["created_at"]),
            enabled_at=str(row["enabled_at"]) if row["enabled_at"] else None,
        )

    def get(self, skill_id: str) -> SkillRecord | None:
        sid = validate_skill_id(skill_id)
        with self._lock():
            row = self._conn().execute(
                "SELECT * FROM skills WHERE id = ?",
                (sid,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_record(row)

    def list_all(self, *, status: SkillStatus | None = None) -> list[SkillRecord]:
        with self._lock():
            if status is None:
                rows = self._conn().execute(
                    "SELECT * FROM skills ORDER BY created_at ASC, id ASC"
                ).fetchall()
            else:
                rows = self._conn().execute(
                    "SELECT * FROM skills WHERE status = ? ORDER BY created_at ASC, id ASC",
                    (status.value,),
                ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def list_enabled(self) -> list[SkillRecord]:
        return self.list_all(status=SkillStatus.ENABLED)

    def clear_all_for_eval(self) -> None:
        """Remove every skill row and on-disk packages (eval / test isolation)."""
        with self._lock():
            self._conn().execute("DELETE FROM skills")
            self._conn().commit()
        if self.skills_root.is_dir():
            for child in self.skills_root.iterdir():
                if child.is_dir():
                    shutil.rmtree(child)

    def create_draft(
        self,
        *,
        name: str,
        description: str,
        instructions_md: str,
        skill_id: str | None = None,
        proposed_by: str = "agent",
    ) -> SkillRecord:
        sid = validate_skill_id(skill_id) if skill_id else slugify_skill_id(name)
        if self.get(sid) is not None:
            raise ValueError(f"Skill {sid!r} already exists")
        created = _utc_now()
        package = SkillPackage(
            skill_id=sid,
            name=name.strip(),
            description=description.strip(),
            instructions_md=instructions_md.strip(),
        )
        manifest_json = json.dumps(package.manifest_dict())
        with self._lock():
            self._conn().execute(
                """
                INSERT INTO skills (
                    id, name, description, status, instructions_md,
                    manifest_json, proposed_by, created_at, enabled_at
                ) VALUES (?, ?, ?, 'draft', ?, ?, ?, ?, NULL)
                """,
                (
                    sid,
                    package.name,
                    package.description,
                    package.instructions_md,
                    manifest_json,
                    proposed_by,
                    created,
                ),
            )
            self._conn().commit()
        logger.info("Skill draft created id=%s proposed_by=%s", sid, proposed_by)
        record = self.get(sid)
        assert record is not None
        return record

    def enable(self, skill_id: str) -> SkillRecord:
        """Promote a draft to enabled and write the on-disk package."""
        record = self.get(skill_id)
        if record is None:
            raise KeyError(f"Unknown skill {skill_id!r}")
        if record.status == SkillStatus.ENABLED:
            return record
        if record.status == SkillStatus.DISABLED:
            raise ValueError(f"Skill {skill_id!r} is disabled; create a new draft instead")

        package = SkillPackage(
            skill_id=record.skill_id,
            name=record.name,
            description=record.description,
            instructions_md=record.instructions_md,
        )
        write_skill_package(self.skills_root, package)
        enabled_at = _utc_now()
        manifest_json = json.dumps(package.manifest_dict())
        with self._lock():
            self._conn().execute(
                """
                UPDATE skills SET status = 'enabled', enabled_at = ?, manifest_json = ?
                WHERE id = ?
                """,
                (enabled_at, manifest_json, record.skill_id),
            )
            self._conn().commit()
        logger.info("Skill enabled id=%s path=%s", record.skill_id, self.skills_root)
        updated = self.get(record.skill_id)
        assert updated is not None
        return updated

    def invoke_instructions(self, skill_id: str) -> str:
        """Return playbook text for an enabled skill (registry + disk check)."""
        record = self.get(skill_id)
        if record is None:
            raise KeyError(f"Unknown skill {skill_id!r}")
        if record.status != SkillStatus.ENABLED:
            raise ValueError(
                f"Skill {skill_id!r} is {record.status.value}; only enabled skills can be invoked."
            )
        on_disk = parse_skill_package(self.skills_root, record.skill_id)
        body = on_disk.instructions_md if on_disk else record.instructions_md
        return (
            f"# Skill: {record.name} ({record.skill_id})\n\n"
            f"{record.description}\n\n"
            f"## Instructions\n\n{body}"
        )

    def format_enabled_skills_block(self) -> str:
        enabled = self.list_enabled()
        if not enabled:
            return "(no enabled skills yet)"
        lines = []
        for skill in enabled:
            lines.append(f"- {skill.skill_id}: {skill.name} — {skill.description}")
        return "\n".join(lines)