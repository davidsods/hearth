"""HEA-243: unified hearth.db store and migrations."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
from pathlib import Path

import httpx
import pytest
from openai import AsyncOpenAI

from hearth_nb.action_journal import ActionJournalStore, journal_store, reset_journal_store_for_tests
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.briefing.runtime import SQLiteBriefingStore
from hearth_nb.document_memory import HearthDbStore, hearth_db_store, resolve_hearth_db_path
from hearth_nb.lists.runtime import SQLiteNamedListsStore, get_lists_store, reset_lists_store_for_tests
from hearth_nb.reminders.runtime import Reminder, SQLiteReminderStore
from hearth_nb.skills.registry import SkillRegistry
from hearth_nb.store.db import get_hearth_db, open_hearth_connection
from hearth_nb.store.migrate import (
    CURRENT_SCHEMA_VERSION,
    SchemaTooNewError,
    _MIGRATIONS_BY_VERSION,
    apply_migrations,
)
from hearth_nb.store.session_store import HearthThreadSessionStore

FLAG = "HEARTH_NB_HISTORY_ENABLED"
SYSTEM = "You are Hearth."


_OPEN_HEARTH_DB_SNIPPET = """
from pathlib import Path
import sys
from hearth_nb.store.db import open_hearth_connection, reset_hearth_db_cache_for_tests
reset_hearth_db_cache_for_tests()
open_hearth_connection(Path(sys.argv[1]))
"""


def test_migrations_from_empty(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    conn = open_hearth_connection(db)
    row = conn.execute("SELECT MAX(version) FROM hearth_schema_version").fetchone()
    assert int(row[0]) == CURRENT_SCHEMA_VERSION
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='preferences'"
    ).fetchone()
    assert (
        conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='research_turn_cache'"
        ).fetchone()
        is None
    )


def test_migrations_from_version_2_applies_three_through_five(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database stopped at m0002 still picks up later migrations in order."""
    from hearth_nb.store import migrate as migrate_mod
    from hearth_nb.store.db import reset_hearth_db_cache_for_tests

    db = tmp_path / "v2.db"
    partial = {1: _MIGRATIONS_BY_VERSION[1], 2: _MIGRATIONS_BY_VERSION[2]}
    monkeypatch.setattr(migrate_mod, "_MIGRATIONS_BY_VERSION", partial)
    monkeypatch.setattr(migrate_mod, "CURRENT_SCHEMA_VERSION", max(partial))
    reset_hearth_db_cache_for_tests()
    open_hearth_connection(db)
    conn = sqlite3.connect(db)
    versions = {int(row[0]) for row in conn.execute("SELECT version FROM hearth_schema_version")}
    assert versions == {1, 2}
    conn.close()

    monkeypatch.setattr(migrate_mod, "_MIGRATIONS_BY_VERSION", dict(_MIGRATIONS_BY_VERSION))
    monkeypatch.setattr(migrate_mod, "CURRENT_SCHEMA_VERSION", CURRENT_SCHEMA_VERSION)
    reset_hearth_db_cache_for_tests()
    conn = open_hearth_connection(db)
    versions = {int(row[0]) for row in conn.execute("SELECT version FROM hearth_schema_version")}
    assert versions == {1, 2, 3, 4, 5}
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='approvals'"
    ).fetchone()
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='sessions'"
    ).fetchone()
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='thread_photos'"
    ).fetchone()
    assert (
        conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='research_turn_cache'"
        ).fetchone()
        is None
    )
    conn.close()


def test_research_cache_table_lazy_when_flag_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.research_turn import _ensure_research_cache_schema
    from hearth_nb.store.db import reset_hearth_db_cache_for_tests

    monkeypatch.setenv("HEARTH_NB_RESEARCH_ENABLED", "1")
    reset_hearth_db_cache_for_tests()
    db = tmp_path / "flag-on.db"
    conn = open_hearth_connection(db)
    assert int(conn.execute("SELECT MAX(version) FROM hearth_schema_version").fetchone()[0]) == 5
    assert (
        conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='research_turn_cache'"
        ).fetchone()
        is None
    )
    _ensure_research_cache_schema(conn)
    conn.commit()
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='research_turn_cache'"
    ).fetchone()
    conn.close()


def test_migrations_idempotent(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    open_hearth_connection(db)
    conn = open_hearth_connection(db)
    count = conn.execute("SELECT COUNT(*) FROM hearth_schema_version").fetchone()[0]
    assert count == len(_MIGRATIONS_BY_VERSION)
    versions = {int(row[0]) for row in conn.execute("SELECT version FROM hearth_schema_version")}
    assert versions == set(_MIGRATIONS_BY_VERSION)
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='sessions'"
    ).fetchone()


def test_schema_too_new_rejected(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE hearth_schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO hearth_schema_version VALUES (?, '2099-01-01T00:00:00+00:00')",
        (CURRENT_SCHEMA_VERSION + 1,),
    )
    conn.commit()
    conn.close()
    with pytest.raises(SchemaTooNewError):
        open_hearth_connection(db)


def test_feature_round_trips_on_hearth_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "nb").mkdir()
    db = data / "nb" / "hearth.db"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(db))

    mem = hearth_db_store(data)
    mem.set_preference("color", "blue")
    assert mem.get_preference("color") is not None

    lists = get_lists_store()
    lists.add_items(chat_id="c", list_name="groceries", items=["milk"])
    items, _ = lists.items_for_list(chat_id="c", list_name="groceries")
    assert items == ["milk"]

    reminders = SQLiteReminderStore(db)
    row = Reminder(
        id="r1",
        source_message_id="s1",
        chat_id="c",
        text="water plants",
        due_at_utc="2099-01-01T00:00:00+00:00",
        tz="UTC",
        status="pending",
        created_at="2099-01-01T00:00:00+00:00",
    )
    reminders.upsert(row)
    assert reminders.get("r1") is not None

    briefing = SQLiteBriefingStore(db)
    from hearth_nb.briefing.runtime import BriefingSchedule
    from datetime import datetime, timezone

    ts = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    briefing.upsert(
        BriefingSchedule("c", 8, 0, "America/Los_Angeles", True, None, ts)
    )
    assert briefing.get() is not None

    skills = SkillRegistry(db, tmp_path / "skills")
    skills.create_draft(name="Demo", description="d", instructions_md="do thing")

    gate = ApprovalGate(PendingApprovalStore(db))
    gate._memory.save_pending_approval("c", "t", {"x": 1})  # noqa: SLF001
    assert gate.has_pending("c")

    journal_store(data).record(
        chat_id="c",
        action_type="preference_save",
        forward={"key": "color"},
        inverse={"key": "color"},
    )
    assert journal_store(data).newest_open("c") is not None


def test_hearth_db_mode_0600(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    open_hearth_connection(db)
    mode = stat.S_IMODE(db.stat().st_mode)
    assert mode == 0o600
    for suffix in ("-wal", "-shm"):
        sidecar = db.with_name(db.name + suffix)
        if sidecar.is_file():
            assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600


def test_m0001_rolls_back_when_a_statement_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.store import migrate as migrate_mod
    from hearth_nb.store.migrations import m0001_core_tables as m1
    db = tmp_path / "hearth.db"
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row

    def failing_upgrade(c: sqlite3.Connection) -> None:
        for index, stmt in enumerate(m1._STATEMENTS):
            if index == 2:
                raise sqlite3.OperationalError("injected migration failure")
            c.execute(stmt.strip())

    monkeypatch.setattr(
        migrate_mod,
        "_MIGRATIONS_BY_VERSION",
        {1: failing_upgrade, **{k: v for k, v in migrate_mod._MIGRATIONS_BY_VERSION.items() if k != 1}},
    )

    with pytest.raises(sqlite3.OperationalError, match="injected"):
        apply_migrations(conn)

    version = conn.execute("SELECT MAX(version) FROM hearth_schema_version").fetchone()[0]
    assert version is None
    for table in ("preferences", "reminders", "list_items", "thread_documents"):
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone() is None
    conn.close()


def test_migration_runner_fills_a_future_gap_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Databases that skipped m0003 (gap) still accept m0003 when it lands later."""
    from hearth_nb.store import migrate as migrate_mod
    from hearth_nb.store.db import reset_hearth_db_cache_for_tests

    db = tmp_path / "gap.db"
    without_three = {k: v for k, v in _MIGRATIONS_BY_VERSION.items() if k != 3}
    monkeypatch.setattr(migrate_mod, "_MIGRATIONS_BY_VERSION", without_three)
    monkeypatch.setattr(migrate_mod, "CURRENT_SCHEMA_VERSION", max(without_three))
    reset_hearth_db_cache_for_tests()
    open_hearth_connection(db)
    conn = sqlite3.connect(db)
    versions = {int(row[0]) for row in conn.execute("SELECT version FROM hearth_schema_version")}
    assert versions == {1, 2, 4, 5}
    conn.close()

    monkeypatch.setattr(migrate_mod, "_MIGRATIONS_BY_VERSION", dict(_MIGRATIONS_BY_VERSION))
    monkeypatch.setattr(migrate_mod, "CURRENT_SCHEMA_VERSION", CURRENT_SCHEMA_VERSION)
    reset_hearth_db_cache_for_tests()
    conn = open_hearth_connection(db)
    apply_migrations(conn)
    versions = {int(row[0]) for row in conn.execute("SELECT version FROM hearth_schema_version")}
    assert versions == {1, 2, 3, 4, 5}
    conn.close()


def test_open_hearth_connection_reuses_registered_handle(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    first = open_hearth_connection(db)
    second = open_hearth_connection(db)
    assert first is second


def test_concurrent_first_open_from_two_processes(tmp_path: Path) -> None:
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    src = root / "src"
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (env.get("PYTHONPATH", ""), str(src)) if p
    )

    db = tmp_path / "concurrent.db"
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _OPEN_HEARTH_DB_SNIPPET, str(db)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for _ in range(2)
    ]
    for proc in procs:
        _stderr = proc.communicate(timeout=60)[1]
        assert proc.returncode == 0, _stderr
    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT MAX(version) FROM hearth_schema_version").fetchone()
        assert int(row[0]) == CURRENT_SCHEMA_VERSION
    finally:
        conn.close()


def test_no_extra_db_files_except_traces(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    requests: list[dict] = []
    replies = ["Hello there.", "Sure."]

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        events = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": replies.pop(0)}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text="".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n",
        )

    def client(**kwargs):
        kwargs["http_client"] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        return AsyncOpenAI(**kwargs)

    monkeypatch.setattr("nanobot.providers.openai_compat_provider.AsyncOpenAI", client)
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    data = tmp_path / "data"
    for name, value in {
        "HOME": tmp_path / "home",
        "HEARTH_DATA_DIR": str(data),
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
        "HEARTH_OLLAMA_MODEL": "llama3.2",
        "HEARTH_OLLAMA_NUM_CTX": "4096",
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_NB_REMINDERS_ENABLED": "1",
        "HEARTH_TRACING": "1",
        FLAG: "1",
    }.items():
        monkeypatch.setenv(name, str(value))

    from hearth_nb.app import chat
    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
    from hearth_nb.lists.runtime import get_lists_store

    asyncio.run(chat("Add eggs to my groceries list", system_prompt=SYSTEM, tool_pool=()))
    gate = ApprovalGate(PendingApprovalStore(resolve_hearth_db_path(data)))
    gate._memory.save_pending_approval("telegram:1", "demo", {})  # noqa: SLF001
    get_lists_store().add_items(chat_id="telegram:1", list_name="groceries", items=["bread"])
    HearthDbStore(resolve_hearth_db_path(data)).set_preference("units", "metric")
    journal_store(data).record(
        chat_id="telegram:1",
        action_type="list_add",
        forward={},
        inverse={},
    )
    store = HearthThreadSessionStore(resolve_hearth_db_path(data))
    store.initialize(data / "nb")

    db_files = {p.name for p in data.rglob("*.db")}
    assert db_files <= {"hearth.db", "traces.db"}
    assert (data / "nb" / "hearth.db").is_file()