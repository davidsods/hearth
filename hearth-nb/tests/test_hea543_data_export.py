"""Export everything to a ZIP on this Mac, end to end through chat (HEA-543). Synthetic data only."""

import asyncio
import json
import re
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import hearth_nb
from hearth_nb import app, data_export, follow_through, goals
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.document_memory import hearth_db_store
from hearth_nb.quiet_hours import QuietStore
from hearth_nb.saved_articles import _Store as ArticleStore
from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
from hearth_nb.store.db import get_hearth_db
from hearth_nb.triggers import TriggerStore
from hearth_nb.turn_policy import route_turn
from hearth_nb.watch.service import WatchService

_CHAT = _USER = "12345"
_OTHER = "99999"
_NOW = "2026-05-01T09:00:00+00:00"
_TOKEN = "123456789:AAFixtureFixtureFixtureFixtureFixtur"
_PLAIN = "correct horse battery"  # a secret only its setting's name gives away


@pytest.fixture
def local(monkeypatch, tmp_path):
    for name, value in {
        "HOME": str(tmp_path), "HEARTH_DATA_DIR": str(tmp_path / "data"), "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:9",
        "HEARTH_EGRESS_EVAL_MODE": "1", data_export.FLAG: "1", "HEARTH_NB_PERSISTED_APPROVALS_ENABLED": "0",
        "HEARTH_NB_CONFIRM_BUTTONS_ENABLED": "0", "FIXTURE_SERVICE_PASSWORD": _PLAIN, "FIXTURE_TOKEN_BUDGET": "100000000",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)

    async def route(text, *_args, **_kwargs):
        return route_turn(text)

    monkeypatch.setattr(app, "resolve_turn_route", route)
    settings = app.load_settings()
    return SimpleNamespace(settings=settings, gate=approval_gate_for(settings), data=Path(settings.data_dir), tmp=tmp_path)


def _insert(local, table, **row):
    with get_hearth_db(local.data).conn as conn:
        conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


def _note(local, body, status="active"):
    _insert(local, "notes", body=body, body_norm=body.casefold(), source_chat_id=_CHAT, status=status, created_at=_NOW, updated_at=_NOW)


def fill(local):
    hearth_db_store(local.data).set_preference("favorite_tea", "oolong")
    _note(local, "The ferry leaves at 7:15")
    _note(local, "A note I deleted", "deleted")
    for name, contact in (("Ana Fixture", 0), ("Address Book Only", 1)):
        _insert(local, "people", name=name, name_norm=name.casefold(), phone="+1 787 555 0101", status="active", contacts_only=contact, created_at=_NOW, updated_at=_NOW)
    for chat, item in ((_CHAT, "mangoes"), (_OTHER, "telescope")):
        _insert(local, "list_items", chat_id=chat, list_key="groceries", list_label="Groceries", item_text=item, created_at=_NOW)
        _insert(local, "reminders", id=f"r-{chat}", chat_id=chat, text=f"Buy {item}", due_at_utc=_NOW, tz="UTC", status="pending", created_at=_NOW)
        _insert(local, "important_dates", chat_id=chat, name_key=item, name=f"{item} day", kind="birthday", day="05-01", tz="UTC")
        _insert(local, "scheduled_jobs", id=f"j-{chat}", chat_id=chat, cron_expr="0 8 * * *", tz="UTC", schedule_text="every day at 8", request_text=f"Check {item} prices", created_at_ms=1_777_000_000_000)
    _insert(local, "reminder_recurrence", reminder_id=f"r-{_CHAT}", rule="FREQ=DAILY", cron_expr="0 9 * * *", tz="UTC", description="every day at 9:00")
    _insert(local, "skills", id="s1", name="tea-timer", description="Times tea", status="enabled", instructions_md="Steep\nthree minutes", created_at=_NOW)
    QuietStore(local.data)
    _insert(local, "quiet_hours", chat_id=_CHAT, windows=json.dumps([{"days": [0, 1], "start": "22:00", "end": "07:00", "urgent": "", "tz": "UTC"}]))
    TriggerStore(local.data)
    _insert(local, "event_triggers", chat_id=_CHAT, kind="mail", sender="Fixture School", topic="", minutes=0, folder="", since=0)


def _say(local, text, **who):
    ids = {"chat_id": _CHAT, "user_id": _USER, **who}
    return asyncio.run(app.chat(text, settings=local.settings, approval_gate=local.gate, source_message_id="11", **ids))


def _confirm(local, reply, answer="yes"):
    pending = local.gate.get_pending(_CHAT)
    mark_confirm_delivered_after_send(local.gate, _CHAT, pending.action_id, user_id=_USER, sent_text=reply)
    return _say(local, answer)


def _zips(local):
    return sorted((local.data / "files").rglob("*.zip"))


def _files(path):
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        return {name: archive.read(name).decode() for name in archive.namelist()}


def _export(local):
    done = _confirm(local, _say(local, "Export all my Hearth data"))
    [path] = _zips(local)
    return done, _files(path)


# ---------------------------------------------------------------- through chat


def test_export_waits_for_yes_then_saves_a_private_dated_zip(local):
    fill(local)
    reply = _say(local, "Export all my Hearth data")
    assert "need your approval" in reply and "- Notes: 1" in reply and "- People: 1" in reply and not _zips(local)
    assert "ferry" not in reply and "oolong" not in reply  # counts only
    assert "ferry" not in repr(local.gate.get_pending(_CHAT))  # nor in the saved approval
    done = _confirm(local, reply)
    [path] = _zips(local)
    assert str(path) in done and re.fullmatch(r"hearth-export-\d{4}-\d\d-\d\d\.zip", path.name)
    assert path.stat().st_mode & 0o777 == 0o600
    files = _files(path)
    manifest = json.loads(files["manifest.json"])
    assert manifest["files"] == sorted(files) and manifest["total"] == sum(manifest["counts"].values()) == 10
    assert {key for key, count in manifest["counts"].items() if count} == {
        "preferences", "notes", "people", "lists", "reminders", "important_dates", "scheduled_tasks", "skills", "quiet_hours", "alerts"}
    for key, count in manifest["counts"].items():
        assert len(json.loads(files.get(f"data/{key}.json", "[]"))) == count
    assert json.loads(files["data/reminders.json"])[0]["repeats"] == "every day at 9:00"
    assert json.loads(files["data/people.json"])[0]["phone"] == "+1 787 555 0101"
    assert "- mangoes" in files["readable/lists.md"] and "ferry leaves" in files["readable/notes.md"] and "three minutes" in files["readable/skills.md"]
    assert files["readable/reminders.md"].count("Buy mangoes") == 1 and "- Repeats: every day at 9:00" in files["readable/reminders.md"]
    assert "Minutes before" not in files["readable/alerts.md"]
    assert "Notes: 1" in files["README.md"] and "isn't encrypted" in files["README.md"]


def test_other_chats_deleted_notes_and_contacts_stay_out(local):
    fill(local)
    everything = "\n".join(_export(local)[1].values())
    assert not [word for word in ("telescope", "A note I deleted", "Address Book Only", _CHAT, _OTHER) if word in everything]


def test_no_saves_nothing(local):
    fill(local)
    _confirm(local, _say(local, "Export all my Hearth data"), "no")
    assert not _zips(local)


def test_a_second_export_never_replaces_the_first(local):
    fill(local)
    _export(local)
    first = _zips(local)[0].read_bytes()
    _confirm(local, _say(local, "Export all my Hearth data"))
    assert len(_zips(local)) == 2 and first in [path.read_bytes() for path in _zips(local)]


def test_the_export_is_read_again_at_yes(local):
    fill(local)
    reply = _say(local, "Export all my Hearth data")
    _note(local, "Added while deciding")
    _confirm(local, reply)
    assert "Added while deciding" in _files(_zips(local)[0])["readable/notes.md"]


def test_empty_group_chat_and_flag_off(local, monkeypatch):
    assert _say(local, "Export all my Hearth data") == data_export.EMPTY
    fill(local)
    ctx = SimpleNamespace(user_text="Export all my Hearth data", chat_id="-100200", user_id=_USER, trace_channel="telegram", settings=local.settings)
    assert asyncio.run(data_export.handle_turn(ctx)) == data_export.PRIVATE_CHAT
    monkeypatch.setenv(data_export.FLAG, "0")
    ctx.chat_id = _CHAT
    assert not data_export.should_run(ctx) and not _zips(local)


def test_turning_the_flag_off_after_asking_saves_nothing(local, monkeypatch):
    fill(local)
    reply = _say(local, "Export all my Hearth data")
    monkeypatch.setenv(data_export.FLAG, "0")
    _confirm(local, reply)
    assert not _zips(local)


# ---------------------------------------------------------------- secrets


def _assert_card_hidden(files):
    # Eight leading digits catch even a partial leak, unlike four digits
    # which can occur in the microseconds of an unrelated timestamp.
    for name, contents in files.items():
        assert "41111111" not in re.sub(r"[\s-]", "", contents), f"Card digits leaked in {name}"


@pytest.fixture(params=["4111 1111 1111 1111", "4111111111111111"], ids=["spaced", "compact"])
def card_value(request):
    return f"my card number is {request.param}"


def test_hea666_rejects_unmasked_card_in_export(local, monkeypatch, card_value):
    hearth_db_store(local.data).set_preference("bank", card_value)
    detect_secret = data_export.contains_secret
    # Inject a card-detector miss for this value in both masking and ZIP validation.
    monkeypatch.setattr(data_export, "contains_secret", lambda text: text != card_value and detect_secret(text))

    _, files = _export(local)
    assert any(card_value in contents for contents in files.values())
    with pytest.raises(AssertionError, match="Card digits leaked in"):
        _assert_card_hidden(files)


def test_no_secret_reaches_the_zip(local, monkeypatch, card_value):
    timestamp = "2026-05-01T09:00:00.411123+00:00"
    monkeypatch.setenv("HEARTH_TELEGRAM_BOT_TOKEN", _TOKEN)
    fill(local)
    store = hearth_db_store(local.data)
    store.set_preference("router_password", "tulip-fixture")
    _insert(local, "preferences", key="bank", value=card_value, source="user", updated_at=timestamp)
    _note(local, f"Bot: {_TOKEN}")
    _note(local, f"Service login {_PLAIN} for the fixture")
    _note(local, "Header was Authorization: Bearer abcdefabcdefabcdef0123456789")
    _note(local, "api_key=sk-fixture0123456789abcdefghij")
    _note(local, "Budget is 100000000 pesos")
    done, files = _export(local)
    everything = "\n".join(files.values())
    leaked = [s for s in (_TOKEN, _PLAIN, "tulip-fixture", "abcdefabcdef", "sk-fixture") if s in everything]
    assert not leaked
    _assert_card_hidden(files)
    [bank] = [row for row in json.loads(files["data/preferences.json"]) if row["key"] == "bank"]
    assert bank["updated_at"] == timestamp and bank["value"] == data_export.HIDDEN
    readable = files["readable/preferences.md"]
    assert timestamp in readable and f"## bank\n\n- Value: {data_export.HIDDEN}\n" in readable
    assert "Budget is 100000000 pesos" in everything  # a number in a setting named TOKEN_BUDGET isn't a secret
    assert json.loads(files["manifest.json"])["entries_with_hidden_values"] == 6 and "in 6 of them" in done
    assert "Service login" in everything and "for the fixture" in everything


def test_a_saved_page_loses_only_the_line_with_a_card_number(local):
    store = ArticleStore(data_dir=local.data, owner="owner")
    store.save("https://example.com/a", "Paying safely", "First line.\nNever share your card number.\nLast line.", ("money", "home"), "")
    found, masked = data_export.collect(local.data, chat_id=_CHAT, user_id=_USER, library="owner")
    [page] = found["bookmarks"]
    assert page["text"].splitlines()[::2] == ["First line.", "Last line."] and data_export.HIDDEN in page["text"]
    assert page["tags"] == ["money", "home"] and masked == 1
    assert not data_export.collect(local.data, chat_id=_CHAT, user_id=_OTHER, library="telegram:9:9")[0]["bookmarks"]
    assert "Paying safely" in _export(local)[1]["readable/bookmarks.md"]


def test_a_secret_that_slips_through_stops_the_export(local, monkeypatch):
    fill(local)
    reply = _say(local, "Export all my Hearth data")
    _note(local, f"Service login {_PLAIN}")
    monkeypatch.setattr(data_export, "_record", lambda section, row, secrets: ({"text": str(tuple(row)), "list": "", "item": ""}, False))
    assert "couldn't make the export" in _confirm(local, reply) and not _zips(local)


def test_a_long_tracking_number_is_kept(local):
    import sqlite3

    path = local.data / "nb" / "package_watches.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE packages (chat_id TEXT, number TEXT, watching INTEGER, state TEXT, since REAL, seen REAL)")
        db.execute("INSERT INTO packages VALUES (?, '9400111111111111', 1, 'On its way', 1777000000, 0)", (_CHAT,))
    found, masked = data_export.collect(local.data, chat_id=_CHAT, user_id=_USER, library="owner")
    assert found["packages"][0]["number"] == "9400111111111111" and found["packages"][0]["watching"] is True and not masked


def test_goals_open_items_and_page_watches(local):
    goals._open(local.data)
    with follow_through._store(local.data):
        pass
    WatchService(local.data)
    _insert(local, "goals", chat_id=_CHAT, title="Learn guitar", step="Tune it", due=1_777_000_000, weekly=1)
    for user in (_USER, _OTHER):
        _insert(local, "follow_through_items", chat=_CHAT, user_id=user, title=f"Call back {user}", title_key=user, closed=0)
    _insert(local, "page_watches", chat_id=_CHAT, url="https://example.com/p", kind="below", value="20", price=1, content="", met=0, next_check=0, interval_min=60, schedule=json.dumps({"label": "every morning"}))
    found, _masked = data_export.collect(local.data, chat_id=_CHAT, user_id=_USER, library="owner")
    assert found["goals"] == [{"title": "Learn guitar", "step": "Tune it", "due": "2026-04-24T03:06:40+00:00", "weekly": True}]
    assert [item["title"] for item in found["open_items"]] == [f"Call back {_USER}"]
    assert found["page_watches"][0]["schedule"] == "every morning"


# ---------------------------------------------------------------- every table is decided about


def _tables_in_the_code():
    names = set()
    for path in Path(hearth_nb.__file__).parent.rglob("*.py"):
        text = path.read_text()
        names |= set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\(", text))
        if re.search(r"CREATE TABLE IF NOT EXISTS \{", text):
            names |= set(re.findall(r'"(\w+) \(\w+ (?:TEXT|INTEGER)\b', text))
    return names


def test_every_table_is_exported_or_left_out_on_purpose(local):
    tables = _tables_in_the_code()
    assert {"notes", "quiet_hours", "saved_articles", "nudges_off"} <= tables
    exported = {section.table for section in data_export.SECTIONS}
    assert not exported & set(data_export.NOT_EXPORTED)
    assert not tables - exported - set(data_export.NOT_EXPORTED), "decide in data_export.py whether these are the person's data"
    assert not exported - tables


def test_every_exported_column_exists(local):
    """A renamed column would otherwise vanish from exports without a word."""
    source = "\n".join(path.read_text() for path in Path(hearth_nb.__file__).parent.rglob("*.py"))
    for section in data_export.SECTIONS:
        for column in section.columns:
            assert (section.table, column) in data_export._WORKED_OUT or re.search(rf"\b{column} (?:TEXT|INTEGER|REAL)\b", source), (section.table, column)


# ---------------------------------------------------------------- what counts as asking


@pytest.mark.parametrize("text", [
    "Export all my Hearth data", "export my hearth data", "Please export all of my data", "Can you export all my Hearth data?", "Back up all my data",
    "Back up my Hearth data to a zip file", "Download all my Hearth data", "Give me a copy of all my data", "Make me a backup of my Hearth data",
    "Export everything you know about me", "Export everything you have on me", "Export all the data you have about me", "I want to download my data",
    "Create an export of my Hearth data as a zip", "Zip up all my Hearth data", "Export the data in Hearth", "Hey Hearth, export all my data please",
])
def test_asks_for_an_export(text):
    assert data_export.operation(text) == "export"


@pytest.mark.parametrize("text", ["How do I export my data?", "Can I export all my Hearth data?", "Is there a way to download my data?", "How can I back up Hearth?"])
def test_asks_how(text):
    assert data_export.operation(text) == "how"


@pytest.mark.parametrize("text", [
    "Don't export all my Hearth data", "Export my data from Netflix", "How do I export my data from Google?", "Back up my iPhone data", "Back up my Mac",
    "What do you know about me?", "Give me all the information you have on me", "Tell me everything you know about me", "Delete all my Hearth data",
    "Export my grocery list", "Export this chart as a PDF", "Export all my contacts", "Did you export all my data?", "Save my data plan number",
    "Export all my Hearth data every Sunday", "Export all my Hearth data and email it to Ana", "What happens if I export all my data?",
    "Write an email that says export all my Hearth data", "Export all my data to Dropbox", "Remind me to export all my Hearth data", "",
])
def test_leaves_other_messages_alone(text):
    assert data_export.operation(text) is None
