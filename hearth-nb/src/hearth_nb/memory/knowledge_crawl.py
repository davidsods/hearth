"""HEA-502 Part 1: incrementally learn explicit relationships from Contacts."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import unicodedata
from collections import defaultdict
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple

from hearth_nb.contacts.runtime import nb_contacts_enabled, read_me_relations
from hearth_nb.flags import flag_env_value
from hearth_nb.notebook.flags import nb_notes_enabled
from hearth_nb.reply_prompt_guard import reply_looks_like_system_prompt_leak

FLAG = "HEARTH_NB_KNOWLEDGE_CRAWL_ENABLED"
SOURCE = "Contacts"
_BASELINE = "knowledge_crawl_contacts_baseline"
_BATCH_SIZE = 8
_MAX_RELATIONS = 512
contacts_memory_access: ContextVar[bool] = ContextVar("contacts_memory_access", default=False)
# Roles one person normally holds. Contacts labels "spouse" and "partner" share the spouse slot.
_SINGLE_PERSON_ROLES = {
    "wife": "spouse", "husband": "spouse", "spouse": "spouse", "partner": "spouse",
    "mother": "mother", "father": "father",
}
_NOTE_RELATIONSHIP = re.compile(r"\b(?:is (?:my|your) ([a-z]+)|(?:my|your) ([a-z]+) is)\b")

class Relationship(NamedTuple):
    source_key: str
    name: str
    role: str

def _words(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold().replace("’", "'").replace("'", "")
    return " ".join(re.findall(r"[^\W_]+", normalized))

def _key(kind: str, value: str) -> str:
    return sha256(f"{kind}:{value}".encode()).hexdigest()

def _name_key(name: str) -> str:
    return _key("name", _words(name))

def _single_role(role: str | None) -> str | None:
    from hearth_nb.notebook.turn import _canon_rel

    key = (role or "").strip().casefold()
    return _SINGLE_PERSON_ROLES.get(_canon_rel(key) or key)

def _schema(db) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS knowledge_contacts_seen (key TEXT PRIMARY KEY)")

def protect_bootstrap_contacts(db, rows) -> None:
    """Reserve the reviewed names, including proposals the user leaves out."""
    if not rows or not flag_env_value(FLAG):
        return
    _schema(db)
    db.executemany("INSERT OR IGNORE INTO knowledge_contacts_seen VALUES (?)", (
        (_name_key(name),) for row in rows if (name := row.rpartition(" is your ")[0])
    ))

def _relationship(labelled) -> Relationship | None:
    from hearth_nb.memory.bootstrap import _plain, _source_text
    from hearth_nb.notebook.turn import _canon_rel

    label = str(labelled.label() or "").removeprefix("_$!<").removesuffix(">!$_")
    role = _canon_rel(label) or label.casefold()
    if role not in {"parent", "child", "sibling", "spouse", "assistant"} and (
        _canon_rel(role) is None or role == "doctor"
    ):
        return None
    raw_name = str(labelled.value().name() or "")
    name = _plain(raw_name)
    identifier = str(labelled.identifier() or "")
    if (not identifier or not raw_name.isprintable() or not 1 <= len(name) <= 80
            or not any(char.isalpha() for char in name) or not _source_text(name)
            or any(not (char.isalpha() or unicodedata.category(char).startswith("M")
                       or char in " .-'’") for char in name)
            or reply_looks_like_system_prompt_leak(raw_name) or reply_looks_like_system_prompt_leak(name)):
        return None
    return Relationship(_key("record", identifier), name, role)

def _read_contacts() -> list[Relationship] | None:
    from hearth_nb.permission_check.probe import _contacts_status

    if not nb_contacts_enabled() or _contacts_status() != "granted":
        return None
    rows = read_me_relations()
    if rows is None or len(rows) > _MAX_RELATIONS:
        return None
    return [fact for row in rows if (fact := _relationship(row)) is not None]

def _worker_command() -> tuple[str, ...]:
    package_root = str(Path(__file__).resolve().parents[2])
    return (sys.executable, "-I", "-B", "-c", "import runpy, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "runpy.run_module('hearth_nb.memory.knowledge_crawl', run_name='__main__')", package_root)

async def _snapshot() -> list[Relationship] | None:
    # The native Contacts call can block. A separate process makes the read cancellable.
    process = await asyncio.create_subprocess_exec(
        *_worker_command(),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=256 * 1024,
    )
    try:
        async with asyncio.timeout(5):
            stdout, _ = await process.communicate()
        if process.returncode == 0 and (snapshot := json.loads(stdout)) is not None:
            return [Relationship(*entry) for entry in snapshot]
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    return None

def _checkpoint(db, snapshot: list[Relationship]) -> None:
    with db:
        db.execute("BEGIN IMMEDIATE")
        _schema(db)
        baseline = not db.execute("SELECT 1 FROM storage_meta WHERE key=?", (_BASELINE,)).fetchone()
        if baseline:
            # Older bootstrap runs left no evidence history. Start from the current snapshot.
            db.executemany("INSERT OR IGNORE INTO knowledge_contacts_seen VALUES (?)", (
                (key,) for fact in snapshot for key in (fact.source_key, _name_key(fact.name))
            ))
            db.execute("INSERT INTO storage_meta VALUES (?, 'yes')", (_BASELINE,))
        else:
            _learn_batch(db, snapshot)

def _learn_batch(db, snapshot: list[Relationship]) -> None:
    from hearth_nb.notebook.turn import _canon_rel

    roles = defaultdict(set)
    remaining = []
    for fact in snapshot:
        roles[_name_key(fact.name)].add(fact.role)
        if len(remaining) < _BATCH_SIZE and not db.execute(
            "SELECT 1 FROM knowledge_contacts_seen WHERE key=?", (fact.source_key,)
        ).fetchone():
            remaining.append(fact)
    if not remaining:
        return

    # Include deleted rows. User corrections and explicit memories take precedence.
    known_people = {_name_key(row[0]) for row in db.execute("SELECT name FROM people")}
    known_notes = [f" {_words(row[0])} " for row in db.execute("SELECT body FROM notes")]
    noted_roles = set()
    for note in known_notes:
        for named_role, leading_role in _NOTE_RELATIONSHIP.findall(note):
            role = named_role or leading_role
            noted_roles.add(_canon_rel(role) or role)
    preferences = {row[0] for row in db.execute("SELECT key FROM preferences")}
    held_roles = {_single_role(row[0]) for row in db.execute("SELECT relationship FROM people")} - {None}
    held_roles |= {_single_role(key.removesuffix("_name")) for key in preferences if key.endswith("_name")} - {None}
    held_roles |= {_single_role(role) for role in noted_roles} - {None}
    snapshot_roles = defaultdict(set)
    for fact in snapshot:
        snapshot_roles[_single_role(fact.role)].add(_name_key(fact.name))
    now = datetime.now(timezone.utc).isoformat()
    for fact in remaining:
        name_key = _name_key(fact.name)
        if not db.execute("INSERT OR IGNORE INTO knowledge_contacts_seen VALUES (?)", (fact.source_key,)).rowcount:
            continue
        if not db.execute("INSERT OR IGNORE INTO knowledge_contacts_seen VALUES (?)", (name_key,)).rowcount:
            continue
        single = _single_role(fact.role)
        if (name_key in known_people or len(roles[name_key]) > 1 or f"{fact.role}_name" in preferences
                or fact.role in noted_roles
                or (single is not None and (single in held_roles or len(snapshot_roles[single]) > 1))
                or any(f" {_words(fact.name)} " in note for note in known_notes)):
            continue
        db.execute(
            "INSERT INTO people (name, name_norm, relationship, created_at, updated_at, contacts_only) "
            "VALUES (?, ?, ?, ?, ?, 1)",
            (fact.name, fact.name.casefold(), fact.role, now, now),
        )

def _enabled() -> bool:
    return flag_env_value(FLAG) and nb_contacts_enabled() and nb_notes_enabled()

async def _crawl(lane) -> None:
    from hearth_nb.memory.bootstrap import _MARKER

    if not _enabled() or not lane.db.execute("SELECT 1 FROM storage_meta WHERE key=?", (_MARKER,)).fetchone():
        return
    snapshot = await _snapshot()
    if snapshot is not None and not await asyncio.to_thread(lane.power) and lane.eligible() and _enabled():
        _checkpoint(lane.db, snapshot)

def register(lane) -> None:
    if flag_env_value(FLAG):
        from functools import partial

        lane.recurring_job = partial(_crawl, lane)

def source_people(db, *, recent: bool = False) -> list[int]:
    if recent:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        return [row[0] for row in db.execute(
            "SELECT id FROM people WHERE contacts_only=1 AND status='active' AND created_at>=? "
            "ORDER BY created_at DESC, id DESC LIMIT 5", (cutoff,)
        )]
    return [row[0] for row in db.execute("SELECT id FROM people WHERE contacts_only=1")]

if __name__ == "__main__":
    print(json.dumps(_read_contacts(), ensure_ascii=False))
