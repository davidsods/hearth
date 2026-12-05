"""SQLite skill registry + SKILL.md packages (no hearth_daemon import)."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from hearth_nb.skills.allowlist import assert_custom_skill_may_be_proposed, assert_skill_allowlisted, validate_skill_id


def slugify_skill_id(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-") or "skill"
    if len(base) > 63:
        base = base[:63].rstrip("-")
    return validate_skill_id(base)


@dataclass(frozen=True)
class SkillPackage:
    skill_id: str
    name: str
    description: str
    instructions_md: str


def write_skill_package(skills_root: Path, package: SkillPackage) -> Path:
    dest = skills_root / validate_skill_id(package.skill_id)
    dest.mkdir(parents=True, exist_ok=True)
    body = (
        f"---\nname: {package.skill_id}\ndescription: {package.description}\n"
        'metadata: {"hearth":{"format":"hearth-skill-v1"}}\n---\n\n'
        f"# {package.name}\n\n{package.description}\n\n## Instructions\n\n{package.instructions_md}\n"
    )
    (dest / "SKILL.md").write_text(body, encoding="utf-8")
    return dest


def parse_skill_package(skills_root: Path, skill_id: str) -> SkillPackage | None:
    path = skills_root / validate_skill_id(skill_id) / "SKILL.md"
    if not path.is_file():
        return None
    try:
        body = path.read_text(encoding="utf-8")
        idx = body.find("## Instructions")
        instructions_md = body[idx + 15 :].strip() if idx >= 0 else body.strip()
        return SkillPackage(validate_skill_id(skill_id), skill_id, "", instructions_md)
    except OSError:
        return None


class SkillStatus(str, Enum):
    DRAFT = "draft"
    ENABLED = "enabled"
    DISABLED = "disabled"


@dataclass(frozen=True)
class SkillRecord:
    skill_id: str
    name: str
    description: str
    status: SkillStatus
    instructions_md: str
    proposed_by: str
    created_at: str
    enabled_at: str | None = None


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class SkillRegistry:
    def __init__(self, db_path: Path, skills_root: Path) -> None:
        self.skills_root = Path(skills_root)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(
                "CREATE TABLE IF NOT EXISTS skills ("
                "id TEXT PRIMARY KEY, name TEXT, description TEXT, status TEXT, "
                "instructions_md TEXT, manifest_json TEXT, proposed_by TEXT, "
                "created_at TEXT, enabled_at TEXT);"
                "CREATE TABLE IF NOT EXISTS skill_allowlist (id TEXT PRIMARY KEY);"
            )
            self._conn.commit()

    def _record(self, row: sqlite3.Row) -> SkillRecord:
        try:
            status = SkillStatus(str(row["status"]))
        except ValueError as exc:
            raise ValueError(f"Corrupt registry: invalid status for {row['id']!r}") from exc
        return SkillRecord(
            str(row["id"]), str(row["name"]), str(row["description"]), status,
            str(row["instructions_md"]), str(row["proposed_by"]), str(row["created_at"]),
            str(row["enabled_at"]) if row["enabled_at"] else None,
        )

    def get(self, skill_id: str) -> SkillRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM skills WHERE id=?", (validate_skill_id(skill_id),)).fetchone()
        return self._record(row) if row else None

    def list_all(self) -> list[SkillRecord]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM skills ORDER BY created_at").fetchall()
        return [self._record(r) for r in rows]

    def list_enabled(self) -> list[SkillRecord]:
        return [r for r in self.list_all() if r.status == SkillStatus.ENABLED]

    def clear_all_for_eval(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM skills")
            self._conn.execute("DELETE FROM skill_allowlist")
            self._conn.commit()
        if self.skills_root.is_dir():
            shutil.rmtree(self.skills_root, ignore_errors=True)
            self.skills_root.mkdir(parents=True, exist_ok=True)

    def create_draft(self, *, name: str, description: str, instructions_md: str, skill_id: str | None = None) -> SkillRecord:
        sid = validate_skill_id(skill_id) if skill_id else slugify_skill_id(name)
        assert_custom_skill_may_be_proposed(sid)
        if self.get(sid):
            raise ValueError(f"Skill {sid!r} already exists")
        pkg = SkillPackage(sid, name.strip(), description.strip(), instructions_md.strip())
        created = _utc_now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO skills VALUES (?,?,?,?,?,?,?,?,?)",
                (sid, pkg.name, pkg.description, "draft", pkg.instructions_md,
                 json.dumps({"id": sid}), "agent", created, None),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM skills WHERE id=?", (sid,)).fetchone()
        return self._record(row)

    def enable(self, skill_id: str) -> SkillRecord:
        sid = assert_skill_allowlisted(skill_id)
        rec = self.get(sid)
        if not rec:
            raise KeyError(sid)
        if rec.status == SkillStatus.ENABLED:
            return rec
        if rec.status == SkillStatus.DISABLED:
            raise ValueError(f"Skill {sid!r} is disabled")
        write_skill_package(self.skills_root, SkillPackage(rec.skill_id, rec.name, rec.description, rec.instructions_md))
        ts = _utc_now()
        with self._lock:
            self._conn.execute("UPDATE skills SET status=?, enabled_at=? WHERE id=?", ("enabled", ts, rec.skill_id))
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM skills WHERE id=?", (rec.skill_id,)).fetchone()
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO skill_allowlist (id) VALUES (?)", (sid,))
            self._conn.commit()
        return self._record(row)

    def invoke_instructions(self, skill_id: str) -> str:
        sid = assert_skill_allowlisted(skill_id)
        rec = self.get(sid)
        if not rec:
            raise KeyError(sid)
        if rec.status != SkillStatus.ENABLED:
            raise ValueError(f"Skill {sid!r} is {rec.status.value}; only enabled skills run.")
        try:
            with self._lock:
                ok = self._conn.execute("SELECT 1 FROM skill_allowlist WHERE id=?", (sid,)).fetchone()
        except sqlite3.Error as exc:
            raise ValueError("Skill allowlist unavailable; denying all skills.") from exc
        if not ok:
            raise ValueError(f"Skill {sid!r} is not approved.")
        disk = parse_skill_package(self.skills_root, rec.skill_id)
        if disk is None:
            raise ValueError(f"Skill {sid!r} is enabled but its on-disk package is missing or corrupt.")
        body = disk.instructions_md or rec.instructions_md
        return f"# Skill: {rec.name} ({rec.skill_id})\n\n{rec.description}\n\n## Instructions\n\n{body}"