"""Preference encryption across memory turns, restarts and migration failures."""

import sqlite3
import sys
from contextlib import closing

import pytest

from hearth_nb.document_memory import HearthDbStore
from hearth_nb.keychain.security_framework import STORAGE_KEY_ITEM
from hearth_nb.notebook.chat_hook import try_notebook_early_reply
from hearth_nb.storage_crypto import StorageCryptoError
from hearth_nb.store.db import reset_hearth_db_cache_for_tests
from test_hearth_nb_keychain import FakeDataProtectionSecurity

_FLAG = "HEARTH_MEMORY_ENCRYPTION_ENABLED"


@pytest.fixture
def memory(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setenv(_FLAG, "false")
    keychain = FakeDataProtectionSecurity()
    monkeypatch.setitem(sys.modules, "Security", keychain)
    # The macOS platform gate is outside the storage contract. Fake the Keychain
    # calls at their adapter on platforms with no Security.framework.
    if sys.platform != "darwin":
        from hearth_nb.keychain.security_framework import SecurityFrameworkBackend

        monkeypatch.setattr(SecurityFrameworkBackend, "get", lambda _, *item: keychain.items.get(item))
        monkeypatch.setattr(
            SecurityFrameworkBackend, "add_storage_key",
            lambda _, value: keychain.items.setdefault(STORAGE_KEY_ITEM, value),
        )
    path = tmp_path / "nb" / "hearth.db"
    store = HearthDbStore(path)

    def say(text):
        return try_notebook_early_reply(text, data_dir=tmp_path, chat_id="hea742", source_message_id=None)

    yield path, store, say, keychain
    reset_hearth_db_cache_for_tests()


def _disk_bytes(path):
    wal = path.with_name(path.name + "-wal")
    return path.read_bytes() + (wal.read_bytes() if wal.exists() else b"")


def test_memory_review_migrates_and_scrubs_then_corrects_and_forgets(memory, monkeypatch):
    path, store, say, keychain = memory
    fact = store.set_preference("coffee", "fixture legacy café marker", source="confirmed")
    seat = store.set_preference("seat", "fixture current seat marker")
    with closing(sqlite3.connect(path)) as legacy:
        legacy.execute("PRAGMA secure_delete = OFF")
        legacy.executemany("INSERT INTO preferences VALUES (?, ?, 'user', 'earlier')", [
            ("deleted", "fixture deleted marker " * 500),
            ("updated", "fixture updated marker " * 500),
        ])
        legacy.commit()
        legacy.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        legacy.execute("DELETE FROM preferences WHERE key = 'deleted'")
        legacy.execute("UPDATE preferences SET value = 'replacement' WHERE key = 'updated'")
        legacy.commit()
        legacy.execute("INSERT INTO preferences VALUES ('wal', ?, 'user', 'earlier')",
                       ("fixture wal marker " * 500,))
        legacy.commit()
        legacy.execute("DELETE FROM preferences WHERE key = 'wal'")
        legacy.commit()

    legacy_bytes = _disk_bytes(path)
    markers = (
        fact.value.encode(), seat.value.encode(),
        b"fixture deleted marker", b"fixture updated marker", b"fixture wal marker",
    )
    assert all(marker in legacy_bytes for marker in markers)
    assert not keychain.items
    monkeypatch.setenv(_FLAG, "1")
    review = say("What do you remember about me?")
    assert f"coffee: {fact.value}" in review and "seat: fixture current seat marker" in review
    assert all(marker not in _disk_bytes(path) for marker in markers)

    with closing(sqlite3.connect(path)) as db:
        sealed_preferences = db.execute("SELECT value FROM preferences ORDER BY key").fetchall()
    assert all(isinstance(value, bytes) for (value,) in sealed_preferences)
    reset_hearth_db_cache_for_tests()
    assert review == say("What do you remember about me?")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT value FROM preferences ORDER BY key").fetchall() == sealed_preferences

    reset_hearth_db_cache_for_tests()
    monkeypatch.setenv(_FLAG, "false")
    store = HearthDbStore(path)
    assert store.get_preference("coffee") == fact
    assert store.get_preference("seat") == seat
    assert f"coffee: {fact.value}" in say("What do you remember about me?")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT value FROM preferences ORDER BY key").fetchall() == sealed_preferences
    assert "Reply yes or no" in say("Change my coffee to fixture corrected café marker")
    assert "Now: coffee: fixture corrected café marker" in say("yes")
    assert "coffee: fixture corrected café marker" in say("What do you remember about me?")
    assert store.get_preference("coffee").value == "fixture corrected café marker"
    assert b"fixture corrected" not in _disk_bytes(path)
    assert "Reply yes or no" in say("Forget my coffee")
    assert "Forgot: coffee: fixture corrected café marker" in say("yes")
    assert store.get_preference("coffee") is None
    assert "coffee:" not in say("What do you remember about me?")


def test_conversion_error_rolls_back_and_reports_original_preferences(memory, monkeypatch):
    path, store, say, _ = memory
    facts = [store.set_preference("first", "fixture first"), store.set_preference("second", "fixture second")]
    with closing(sqlite3.connect(path)) as legacy, legacy:
        legacy.execute("""
            CREATE TRIGGER refuse_second BEFORE UPDATE ON preferences
            WHEN OLD.key = 'second'
            BEGIN SELECT RAISE(ABORT, 'synthetic private database detail'); END
        """)
    monkeypatch.setenv(_FLAG, "1")
    reply = say("What do you remember about me?")
    assert "original preferences are still readable" in reply
    assert "synthetic private database detail" not in reply
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT value FROM preferences ORDER BY key").fetchall() == [
            (fact.value,) for fact in facts
        ]
    monkeypatch.setenv(_FLAG, "false")
    assert HearthDbStore(path).list_preferences() == facts


def test_failed_disk_verification_restores_legacy_values(memory, monkeypatch):
    path, store, say, _ = memory
    fact = store.set_preference("coffee", "fixture legacy coffee", source="confirmed")
    read_bytes = type(path).read_bytes

    def read_with_residue(file):
        image = read_bytes(file)
        return image + b"fixture previously deleted value" if file == path else image

    monkeypatch.setattr(type(path), "read_bytes", read_with_residue)
    monkeypatch.setenv(_FLAG, "1")
    reply = say("What do you remember about me?")
    assert "couldn't verify that old preference data was removed" in reply
    assert "original preferences are still readable" in reply
    assert "fixture previously deleted value" not in reply
    monkeypatch.setenv(_FLAG, "false")
    reset_hearth_db_cache_for_tests()
    assert HearthDbStore(path).list_preferences() == [fact]


def test_busy_database_leaves_originals_readable_and_can_retry(memory, monkeypatch):
    path, store, _, _ = memory
    fact = store.set_preference("coffee", "fixture original coffee")
    store._conn.execute("PRAGMA busy_timeout = 0")
    monkeypatch.setenv(_FLAG, "1")
    with closing(sqlite3.connect(path)) as other:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(StorageCryptoError, match="original preferences are still readable"):
            store.get_preference("coffee")
        assert other.execute("SELECT value FROM preferences").fetchone() == (fact.value,)
    assert store.get_preference("coffee") == fact
    assert fact.value.encode() not in _disk_bytes(path)


@pytest.mark.parametrize("missing", [True, False], ids=["missing-key", "wrong-key"])
def test_sealed_preferences_fail_closed(memory, monkeypatch, caplog, missing):
    path, store, say, keychain = memory
    monkeypatch.setenv(_FLAG, "1")
    fact = store.set_preference("coffee", "fixture sealed coffee")
    original_key = keychain.items.pop(STORAGE_KEY_ITEM, None)
    if not missing:
        keychain.items[STORAGE_KEY_ITEM] = b"incorrect-secret-fixture-key!!!!"
    items = keychain.items.copy()
    monkeypatch.delenv(_FLAG)
    reset_hearth_db_cache_for_tests()
    store = HearthDbStore(path)
    reply = say("What do you remember about me?")
    reason = "missing" if missing else "wrong key"
    assert reason in reply
    assert fact.value not in reply
    with pytest.raises(StorageCryptoError, match=reason):
        store.set_preference("coffee", "fixture refused change")
    with pytest.raises(StorageCryptoError, match=reason):
        store.delete_preference("coffee")
    assert keychain.items == items
    assert "incorrect-secret-fixture" not in caplog.text + reply
    assert b"fixture refused change" not in _disk_bytes(path)
    keychain.items[STORAGE_KEY_ITEM] = original_key
    assert store.get_preference("coffee") == fact
