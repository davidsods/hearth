"""SQLite skill registry + SKILL.md packages (no hearth_daemon import)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from hearth_nb.skills.allowlist import assert_custom_skill_may_be_proposed, assert_skill_allowlisted, validate_skill_id
from hearth_nb.store.db import lookup_hearth_handle, open_hearth_connection


def _read_bytes(path: Path) -> bytes:
    """Read a skill file; a research-fixture lane refuses a symlink swapped in after the check."""
    if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
        from hearth_nb.research_fixture import fixture_read_bytes

        return fixture_read_bytes(path, label="nb/skills")
    return path.read_bytes()


def _write_text(path: Path, text: str) -> None:
    if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
        from hearth_nb.research_fixture import fixture_write_text

        fixture_write_text(path, text, label="nb/skills")
        return
    path.write_text(text, encoding="utf-8")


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
    _write_text(dest / "SKILL.md", body)
    return dest


def parse_skill_package(skills_root: Path, skill_id: str) -> SkillPackage | None:
    path = skills_root / validate_skill_id(skill_id) / "SKILL.md"
    if not path.is_file():
        return None
    try:
        body = _read_bytes(path).decode("utf-8")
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


def format_propose_skill_reapproval_hint(rec: SkillRecord) -> str:
    """Exact tool call the model should use after content changed on disk."""
    return (
        f"Skill {rec.skill_id!r} changed and needs approval again. "
        f"Call propose_skill(name={rec.name!r}, description={rec.description!r}, "
        f"instructions={rec.instructions_md!r})."
    )


def compute_skill_package_hash(package_dir: Path) -> str:
    """SHA-256 over package files in stable path order (SKILL.md and siblings)."""
    root = Path(package_dir)
    if not root.is_dir():
        raise ValueError(f"Skill package directory missing: {root}")
    files = sorted(
        (p for p in root.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(root).as_posix(),
    )
    hasher = hashlib.sha256()
    for path in files:
        rel = path.relative_to(root).as_posix()
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(_read_bytes(path))
        hasher.update(b"\0")
    return hasher.hexdigest()


class SkillRegistry:
    def __init__(self, db_path: Path, skills_root: Path) -> None:
        self.skills_root = Path(skills_root)
        self.path = Path(db_path).expanduser()
        shared = lookup_hearth_handle(self.path)
        if shared is not None:
            self._conn = shared.conn
            self._lock = shared.lock
        else:
            self._conn = open_hearth_connection(self.path)
            self._lock = threading.RLock()
        self._conn.row_factory = sqlite3.Row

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
        enabled: list[SkillRecord] = []
        for rec in self.list_all():
            if rec.status != SkillStatus.ENABLED:
                continue
            try:
                self._verify_skill_allowlist(rec.skill_id)
            except ValueError:
                continue
            enabled.append(rec)
        return enabled

    def skill_needs_reapproval(self, skill_id: str) -> bool:
        """True when an enabled skill's on-disk package hash differs from the allowlist."""
        sid = validate_skill_id(skill_id)
        rec = self.get(sid)
        if not rec or rec.status != SkillStatus.ENABLED:
            return False
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT content_hash FROM skill_allowlist WHERE id=?", (sid,)
                ).fetchone()
        except sqlite3.Error:
            return True
        if not row:
            return True
        stored = row["content_hash"]
        if not stored:
            return True
        package_dir = self.skills_root / sid
        try:
            current = compute_skill_package_hash(package_dir)
        except (OSError, ValueError):
            return True
        return current != str(stored)

    def _verify_skill_allowlist(self, skill_id: str) -> None:
        sid = validate_skill_id(skill_id)
        rec = self.get(sid)
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT content_hash FROM skill_allowlist WHERE id=?", (sid,)
                ).fetchone()
        except sqlite3.Error as exc:
            raise ValueError("Skill allowlist unavailable; denying all skills.") from exc
        if not row:
            raise ValueError(f"Skill {sid!r} is not approved.")
        stored = row["content_hash"]
        if not stored:
            if rec:
                raise ValueError(format_propose_skill_reapproval_hint(rec))
            raise ValueError(f"Skill {sid!r} changed and needs approval again.")
        package_dir = self.skills_root / sid
        try:
            current = compute_skill_package_hash(package_dir)
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"Skill {sid!r} is enabled but its on-disk package is missing or corrupt."
            ) from exc
        if current != str(stored):
            if rec:
                raise ValueError(format_propose_skill_reapproval_hint(rec))
            raise ValueError(f"Skill {sid!r} changed and needs approval again.")

    def clear_all_for_eval(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM skills")
            self._conn.execute("DELETE FROM skill_allowlist")
            self._conn.commit()
        if self.skills_root.is_dir():
            shutil.rmtree(self.skills_root, ignore_errors=True)
            self.skills_root.mkdir(parents=True, exist_ok=True)

    def create_draft(self, *, name: str, description: str, instructions_md: str, skill_id: str | None = None, proposed_by: str = "agent") -> SkillRecord:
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
                 json.dumps({"id": sid}), proposed_by, created, None),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM skills WHERE id=?", (sid,)).fetchone()
        return self._record(row)

    def enable(self, skill_id: str) -> SkillRecord:
        sid = assert_skill_allowlisted(skill_id)
        rec = self.get(sid)
        if not rec:
            raise KeyError(sid)
        if rec.status == SkillStatus.DISABLED:
            raise ValueError(f"Skill {sid!r} is disabled")
        if rec.status != SkillStatus.ENABLED:
            write_skill_package(
                self.skills_root,
                SkillPackage(rec.skill_id, rec.name, rec.description, rec.instructions_md),
            )
            ts = _utc_now()
            with self._lock:
                self._conn.execute(
                    "UPDATE skills SET status=?, enabled_at=? WHERE id=?",
                    ("enabled", ts, rec.skill_id),
                )
                self._conn.commit()
        package_dir = self.skills_root / sid
        content_hash = compute_skill_package_hash(package_dir)
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO skill_allowlist (id, content_hash) VALUES (?, ?)",
                (sid, content_hash),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM skills WHERE id=?", (rec.skill_id,)).fetchone()
        return self._record(row)

    def invoke_instructions(self, skill_id: str) -> str:
        sid = assert_skill_allowlisted(skill_id)
        rec = self.get(sid)
        if not rec:
            raise KeyError(sid)
        if rec.status != SkillStatus.ENABLED:
            raise ValueError(f"Skill {sid!r} is {rec.status.value}; only enabled skills run.")
        self._verify_skill_allowlist(sid)
        disk = parse_skill_package(self.skills_root, rec.skill_id)
        if disk is None:
            raise ValueError(f"Skill {sid!r} is enabled but its on-disk package is missing or corrupt.")
        body = disk.instructions_md or rec.instructions_md
        return f"# Skill: {rec.name} ({rec.skill_id})\n\n{rec.description}\n\n## Instructions\n\n{body}"