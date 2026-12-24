"""HEA-439 behavior through chat, SQLite migration, and the real cron timer."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from hearth_nb.app import chat, load_settings
from hearth_nb.action_journal import reset_journal_store_for_tests, undo_newest_action
from hearth_nb.lists import deadlines
from hearth_nb.lists.runtime import get_lists_store, reset_lists_store_for_tests
from hearth_nb.reminders import runtime as reminders
from hearth_nb.store.db import get_hearth_db, reset_hearth_db_cache_for_tests

FLAG = "HEARTH_NB_LIST_DEADLINES_ENABLED"
BASE = datetime(2035, 1, 9, 15, tzinfo=UTC)  # Tuesday, 10 AM in New York.


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", "America/New_York")
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_TRACING", "0")
    reset_lists_store_for_tests()
    reminders.reset_reminder_service_for_tests()
    reset_journal_store_for_tests()
    yield load_settings()
    reset_lists_store_for_tests()
    reminders.reset_reminder_service_for_tests()
    reset_journal_store_for_tests()
    reset_hearth_db_cache_for_tests()


def _request(settings, prompt, *, cid="synthetic"):
    request = deadlines.parse_request(prompt)
    assert request is not None
    return deadlines.deadline_reply(cid, settings, *request, reference=BASE)


def test_full_chat_add_check_read_and_find_missing(settings):
    def say(prompt):
        return asyncio.run(chat(prompt, settings=settings, chat_id="synthetic"))

    assert "basil tags" in say("Add basil tags to my greenhouse list")
    assert "due" in say("Set the due date for basil tags on my greenhouse list to today")
    assert "basil tags" in say("What's due today?")
    assert "Checked off 'basil tags'" in say("Check off basil tags on my greenhouse list")
    assert "basil tags [done]" in say("Show me my greenhouse list")
    assert "No unchecked list items" in say("What's due today?")
    assert "couldn't find 'terracotta pots'" in say("Check off terracotta pots")
    assert get_lists_store().items_for_list(chat_id="synthetic", list_name="greenhouse")[0] == ["basil tags"]


@pytest.mark.parametrize("enabled", ["0", "1"])
@pytest.mark.parametrize("item", [
    "books by Ursula Le Guin", "a book by Ursula Le Guin", "cards by hand", "cards by hand at noon",
    "vendor due diligence", '"vendor due diligence"',
])
def test_plain_add_keeps_non_date_by_or_due_phrase(settings, monkeypatch, enabled, item):
    monkeypatch.setenv(FLAG, enabled)
    reply = asyncio.run(chat(f"Add {item} to my reading list", settings=settings, chat_id="synthetic"))

    assert reply == f"Added {item} to your reading list."
    db = get_hearth_db(settings.data_dir).conn
    assert [tuple(row) for row in db.execute("SELECT item_text, due_date, due_at FROM list_items")] == [
        (item, None, None),
    ]


@pytest.mark.parametrize("clause", ["by Ursula Le Guin", "by hand", "due diligence"])
def test_non_date_clause_after_list_is_not_a_deadline_request(settings, clause):
    assert deadlines.parse_request(f"Add books to my reading list {clause}") is None


@pytest.mark.parametrize("enabled", ["0", "1"])
@pytest.mark.parametrize("clause", ["due Friday", "by Friday", "due by Friday"])
@pytest.mark.parametrize("before_list", [True, False])
def test_author_phrase_before_deadline(settings, monkeypatch, enabled, clause, before_list):
    monkeypatch.setenv(FLAG, enabled)
    item = "books by Ursula Le Guin"
    target = "to my reading list"
    prompt = f"Add {item} {clause} {target}" if before_list else f"Add {item} {target} {clause}"
    db = get_hearth_db(settings.data_dir).conn
    if enabled == "1":
        assert f"'{item}' on reading is due Fri" in asyncio.run(chat(prompt, settings=settings, chat_id="synthetic"))
        [row] = db.execute("SELECT item_text, due_date, due_at FROM list_items")
        assert row["item_text"] == item
        assert datetime.fromisoformat(row["due_date"]).weekday() == 4
        assert row["due_at"] is None
    elif before_list:
        plain_item = f"{item} {clause}"
        assert asyncio.run(chat(prompt, settings=settings, chat_id="synthetic")) == (
            f"Added {plain_item} to your reading list."
        )
        assert [tuple(row) for row in db.execute("SELECT item_text, due_date, due_at FROM list_items")] == [
            (plain_item, None, None),
        ]
    else:
        assert deadlines.parse_request(prompt) is None
        assert db.execute("SELECT count(*) FROM list_items").fetchone()[0] == 0


@pytest.mark.parametrize("prompt", [
    "Add stakes to my garden list due Friday",
    "Add stakes to my garden list due by Friday",
    "Add stakes to my garden list by Friday",
    "Add stakes by Friday to my garden list",
    "Add stakes to my garden list by tomorrow at noon",
    "Add stakes to my garden list due 2027-01-15",
])
def test_supported_deadline_add_forms(settings, prompt):
    assert "'stakes' on garden is due" in _request(settings, prompt)
    db = get_hearth_db(settings.data_dir).conn
    assert db.execute("SELECT count(*) FROM reminders").fetchone()[0] == 0


@pytest.mark.parametrize("when, expected", [
    ("02/03/2035", "Which date"),
    ("Friday at 5", "What time"),
    ("at 5", "What time"),
    ("2035-11-04 at 1:30am", "happens twice"),
])
def test_recognizable_by_deadlines_still_request_clarification(settings, when, expected):
    assert expected in _request(settings, f"Add stakes by {when} to my garden list")
    assert get_lists_store().items_for_list(chat_id="synthetic", list_name="garden")[0] == []


def test_ambiguous_check_asks_for_list_and_changes_only_named_item(settings):
    def say(prompt):
        return asyncio.run(chat(prompt, settings=settings, chat_id="synthetic"))

    for list_name in ("workshop", "garage"):
        say(f"Add gloves to my {list_name} list")
    reply = say("Check off gloves")
    assert "Which item" in reply and "workshop" in reply and "garage" in reply
    db = get_hearth_db(settings.data_dir).conn
    assert db.execute("SELECT count(*) FROM list_items WHERE checked_at IS NOT NULL").fetchone()[0] == 0
    assert "Checked off" in say("Mark gloves as done on my garage list")
    rows = db.execute("SELECT list_key, checked_at IS NOT NULL FROM list_items ORDER BY id").fetchall()
    assert list(map(tuple, rows)) == [("workshop", 0), ("garage", 1)]


def test_check_off_requires_an_exact_trimmed_case_insensitive_name(settings):
    def say(prompt):
        return asyncio.run(chat(prompt, settings=settings, chat_id="synthetic"))

    assert "licorice" in say("Add licorice to my snack list")
    assert "couldn't find 'rice'" in say("Check off rice")
    assert "licorice [done]" not in say("Show me my snack list")
    assert "Checked off 'licorice'" in say('Check off " LICORICE "')


def test_quoted_deadline_add_trims_inner_padding(settings):
    prompt = 'Add " seed packets " to my garden list due Friday'
    assert "'seed packets' on garden is due" in asyncio.run(chat(prompt, settings=settings, chat_id="synthetic"))
    assert "'seed packets' on garden is due" in _request(settings, prompt)
    db = get_hearth_db(settings.data_dir).conn
    assert [tuple(row) for row in db.execute("SELECT item_text, due_date FROM list_items")] == [
        ("seed packets", "2035-01-12"),
    ]


@pytest.mark.parametrize("item", [
    '"buy milk, bread and eggs by Friday and remind me at noon" poster',
    '“the "Buy milk by Friday at noon" poster”',
    '“Buy milk by Friday at noon for the picnic” poster',
])
def test_quoted_deadline_phrase_stays_in_plain_item_text(settings, item):
    reply = asyncio.run(chat(f"Add {item} to my shopping list", settings=settings, chat_id="synthetic"))

    assert reply == f"Added {item} to your shopping list."
    db = get_hearth_db(settings.data_dir).conn
    assert [tuple(row) for row in db.execute("SELECT item_text, due_date, due_at FROM list_items")] == [
        (item, None, None),
    ]


@pytest.mark.parametrize("prompt, item, list_key", [
    ("Add renew passport to my to-dos by Friday", "renew passport", "to-dos"),
    ('Add "buy milk by Monday" poster by Friday to my shopping list', '"buy milk by Monday" poster', "shopping"),
    ('Add “the "Buy milk by Monday at noon" poster” by Friday to my shopping list',
     'the "Buy milk by Monday at noon" poster', "shopping"),
    ("Add ’90s poster to my shopping list by Friday", "’90s poster", "shopping"),
    ("Add '90s poster by Friday to my parents' list", "'90s poster", "parents'"),
    ("Add 'tickets' by Friday to my parents' list", "'tickets'", "parents'"),
    ("Add ‘tickets’ by Friday to my parents’ list", "‘tickets’", "parents'"),
    ("Add ‘tickets’ by Friday to my parents' list", "‘tickets’", "parents'"),
    ("Add ‘tickets’ by Friday to my parents’ places to visit list", "‘tickets’", "parents' places to visit"),
])
def test_deadline_add_keeps_an_unquoted_due_date(settings, prompt, item, list_key):
    assert "is due Fri" in asyncio.run(chat(prompt, settings=settings, chat_id="synthetic"))
    assert "is due Fri" in _request(settings, prompt)
    db = get_hearth_db(settings.data_dir).conn
    assert [tuple(row) for row in db.execute("SELECT item_text, list_key, due_date, due_at FROM list_items")] == [
        (item, list_key, "2035-01-12", None),
    ]


def test_possessive_list_name_resolves_to_one_key_across_turns(settings):
    def say(prompt):
        return asyncio.run(chat(prompt, settings=settings, chat_id="synthetic"))

    assert "is due Fri" in say("Add stakes by Friday to my parents’ list")
    assert "Checked off 'stakes'" in say("Check off stakes on my parents’ list")
    assert "stakes [done]" in say("Show me my parents' list")
    assert "already on" in say("Add stakes to my parents' list")
    assert "Added gloves" in say("Add gloves to my parents' list")
    assert "is due Mon" in say("Set the due date for gloves on my parents’ list to Monday")
    db = get_hearth_db(settings.data_dir).conn
    assert [tuple(row) for row in db.execute(
        "SELECT list_key, item_text, checked_at IS NOT NULL FROM list_items ORDER BY id"
    )] == [("parents'", "stakes", 1), ("parents'", "gloves", 0)]


def test_set_deadline_matches_curly_apostrophe_in_existing_item(settings):
    assert "is due Fri" in _request(settings, "Add Mom’s gift by Friday to my shopping list")
    db = get_hearth_db(settings.data_dir).conn
    item_id = db.execute("SELECT id FROM list_items").fetchone()[0]
    assert "is due Fri" in _request(settings, "Add Mom's gift by Friday to my shopping list")
    assert "'Mom’s gift' on shopping is due Mon" in _request(
        settings, "Set the due date for Mom’s gift on my shopping list to Monday",
    )
    assert [tuple(row) for row in db.execute("SELECT id, item_text, due_date FROM list_items")] == [
        (item_id, "Mom’s gift", "2035-01-15"),
    ]


def test_undo_snapshot_preserves_legacy_list_key(settings):
    store = get_lists_store()
    store.add_items(chat_id="synthetic", list_name="Parents’", items=["stakes"])
    store.add_items(chat_id="synthetic", list_name="Parents'", items=["stakes"])
    snapshot = store.deletion_snapshot("synthetic", "Parents’")
    store.clear_list(chat_id="synthetic", list_name="Parents’")

    assert store.restore_items(snapshot["rows"], snapshot["reminders"])
    assert store.items_for_list(chat_id="synthetic", list_name="Parents’") == (["stakes"], "Parents’")
    assert store.items_for_list(chat_id="synthetic", list_name="Parents'") == (["stakes"], "Parents'")


@pytest.mark.parametrize("text", ["'tickets, maps and posters'", "‘tickets, maps and posters’", '"unpaired'])
def test_mask_list_quotes_leaves_single_and_unpaired_quotes_visible(text):
    assert deadlines.mask_list_quotes(text) == text


def test_expand_item_phrase_ignores_separators_inside_double_quotes(settings):
    from hearth_nb.tools.lists import _expand_item_phrase

    assert _expand_item_phrase('"milk, bread and eggs", “tea and coffee” and pears') == [
        '"milk, bread and eggs"', '“tea and coffee”', "pears",
    ]


@pytest.mark.parametrize("list_name, sibling", [
    ("Parents'", "Parents’"), ("Parents’", "Parents'"), ("Shopping", None), ("Pâtisserie", None),
])
def test_undo_pre_upgrade_list_add_targets_the_original_key(settings, monkeypatch, list_name, sibling):
    from hearth_nb.action_journal import journal_store

    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.setenv(FLAG, "0")
    store = get_lists_store()
    now = datetime.now(UTC)
    due = now + timedelta(days=1)
    item = "anniversary card"
    row, reminder = store.update_item(
        "synthetic", item, list_name, "add", now, due_at=due.isoformat(), limit=due, remind_at=due,
    )
    if sibling:
        store.update_item("synthetic", item, sibling, "add", now, due_at=due.isoformat(), limit=due, remind_at=due)
    payload = {"list_name": list_name, "items": [item]}
    journal_store(settings.data_dir).record(chat_id="synthetic", action_type="list_add", forward=payload, inverse=payload)
    db = get_hearth_db(settings.data_dir).conn
    expected_items = [tuple(item) for item in db.execute("SELECT * FROM list_items WHERE id != ?", (row["id"],))]
    expected_reminders = [tuple(r) for r in db.execute("SELECT * FROM reminders WHERE id != ?", (reminder.id,))]
    expected_count = 1 if sibling else 0
    assert len(expected_items) == len(expected_reminders) == expected_count

    reset_lists_store_for_tests()
    reset_journal_store_for_tests()
    reset_hearth_db_cache_for_tests()
    monkeypatch.setenv(FLAG, "1")
    reply = asyncio.run(chat("Undo that", settings=settings, chat_id="synthetic"))

    reply_label = list_name.replace("’", "'")
    assert reply == f"Undid: removed 1 item(s) from {reply_label}."
    db = get_hearth_db(settings.data_dir).conn
    assert [tuple(row) for row in db.execute("SELECT * FROM list_items")] == expected_items
    assert [tuple(row) for row in db.execute("SELECT * FROM reminders")] == expected_reminders


@pytest.mark.parametrize("stored, requested", [("’", "'"), ("'", "’")])
def test_check_off_matches_apostrophe_styles_without_changing_item_text(settings, stored, requested):
    def say(prompt):
        return asyncio.run(chat(prompt, settings=settings, chat_id="synthetic"))

    item = f"Mom{stored}s birthday gift"
    assert "Added" in say(f"Add {item} to my shopping list")
    db = get_hearth_db(settings.data_dir).conn
    item_id = db.execute("SELECT id FROM list_items").fetchone()[0]
    assert "Checked off" in say(f"Check off Mom{requested}s birthday gift")
    assert [tuple(row) for row in db.execute("SELECT id, item_text, checked_at IS NOT NULL FROM list_items")] == [
        (item_id, item, 1),
    ]


@pytest.mark.parametrize("entry_point", ["tool", "chat"])
def test_plain_add_to_curly_apostrophe_list_supports_scoped_updates(settings, entry_point):
    from hearth_nb.tools.lists import named_list_tools

    async def add():
        if entry_point == "chat":
            return await chat("Add gloves to my parents’ list", settings=settings, chat_id="synthetic")
        tool = next(t for t in named_list_tools() if t.name == "add_to_list")
        reminders.set_reminder_turn_context(reminders.ReminderTurnContext("synthetic", ""))
        return str(await tool.execute(list_name="parents’", item="gloves"))

    assert "Added" in asyncio.run(add())
    assert "Checked off 'gloves'" in _request(settings, "Check off gloves on my parents' list")
    assert "'gloves' on parents' is due" in _request(
        settings, "Set the due date for gloves on my parents' list to Monday"
    )
    db = get_hearth_db(settings.data_dir).conn
    assert [tuple(row) for row in db.execute(
        "SELECT list_key, item_text, checked_at IS NOT NULL, due_date FROM list_items"
    )] == [("parents'", "gloves", 1, "2035-01-15")]


@pytest.mark.parametrize("action_type", ["list_remove", "list_clear"])
@pytest.mark.parametrize("collision", [True, False])
def test_undo_pre_upgrade_list_deletion_checks_for_accent_collision(settings, monkeypatch, action_type, collision):
    from hearth_nb.action_journal import journal_store

    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    journal = journal_store(settings.data_dir)
    legacy = {"list_name": "pastry", "items": ["stencil", "Éclair"]}
    journal.record(chat_id="synthetic", action_type=action_type, forward=legacy, inverse=legacy)
    store = get_lists_store()
    if collision:
        store.add_items(chat_id="synthetic", list_name="pastry", items=["Eclair"])
    store.add_items(chat_id="synthetic", list_name="picnic", items=["Eclair"])
    store.add_items(chat_id="other", list_name="pastry", items=["Eclair"])
    db = get_hearth_db(settings.data_dir).conn
    before = list(map(tuple, db.execute("SELECT * FROM list_items ORDER BY id")))

    reply = asyncio.run(chat("Undo that", settings=settings, chat_id="synthetic"))

    if collision:
        assert "couldn't undo" in reply and "matching item already exists" in reply
        assert list(map(tuple, db.execute("SELECT * FROM list_items ORDER BY id"))) == before
        assert journal.newest_open("synthetic") is not None
    else:
        expected = {
            "list_remove": "Undid: put back 2 item(s) on pastry.",
            "list_clear": "Undid: restored 2 item(s) to pastry.",
        }
        assert reply == expected[action_type]
        assert store.items_for_list(chat_id="synthetic", list_name="pastry")[0] == ["stencil", "Éclair"]
        assert journal.newest_open("synthetic") is None


@pytest.mark.parametrize("item", ['" seed packets "', '“ seed packets ”'])
def test_check_off_matches_padded_quoted_plain_add(settings, item):
    assert asyncio.run(chat(f"Add {item} to my garden list", settings=settings, chat_id="synthetic")) == (
        f"Added {item} to your garden list."
    )
    assert "Checked off" in asyncio.run(
        chat(f"Check off {item.upper()} on my garden list", settings=settings, chat_id="synthetic")
    )
    db = get_hearth_db(settings.data_dir).conn
    assert [tuple(row) for row in db.execute("SELECT item_text, checked_at IS NOT NULL FROM list_items")] == [
        (item, 1),
    ]


@pytest.mark.parametrize("name", ["éclair", "eclair", "E\u0301CLAIR"])
def test_deadline_add_matches_accented_item_without_inserting_duplicate(settings, name):
    store = get_lists_store()
    store.add_items(chat_id="synthetic", list_name="pastry", items=["Éclair"])

    assert "'Éclair' on pastry is due" in _request(settings, f"Add {name} to my pastry list due Friday")
    db = get_hearth_db(settings.data_dir).conn
    assert [tuple(row) for row in db.execute("SELECT item_text, due_date FROM list_items")] == [
        ("Éclair", "2035-01-12"),
    ]
    assert "Checked off 'Éclair'" in _request(settings, f"Check off {name} on my pastry list")


@pytest.mark.parametrize("names, target", [(("Éclàir", "éclÀir"), "éclàir"), (("Eclair", "Éclair"), "eclair")])
def test_ambiguous_accented_matches_leave_items_and_reminders_unchanged(settings, names, target):
    assert "Reminder set" in _request(settings, f"Add {names[0]} to my pastry list due Friday and remind me at 9am")
    db = get_hearth_db(settings.data_dir).conn
    db.execute(
        "INSERT INTO list_items (chat_id, list_key, list_label, item_text, created_at) "
        "VALUES ('synthetic', 'pastry', 'pastry', ?, ?)",
        (names[1], BASE.isoformat()),
    )
    db.commit()
    before = [tuple(row) for row in db.execute("SELECT * FROM list_items ORDER BY id")]
    before_reminders = [tuple(row) for row in db.execute("SELECT * FROM reminders ORDER BY id")]

    assert "Which item" in _request(settings, f"Add {target} to my pastry list due Monday and remind me at 9am")
    assert "Which item" in _request(settings, f"Check off {target} on my pastry list")
    assert [tuple(row) for row in db.execute("SELECT * FROM list_items ORDER BY id")] == before
    assert [tuple(row) for row in db.execute("SELECT * FROM reminders ORDER BY id")] == before_reminders


def test_due_windows_use_local_days_and_chat_boundaries(settings):
    for prompt in (
        "Add seedlings to my garden list due today",
        "Add tray to my garden list due 2035-01-13T04:59:59Z",
        "Add trowel to my garden list due 2035-01-13T05:00:00Z",
        "Add compost to my garden list due Monday",
        "Add expired tags to my garden list due 2035-01-08",
    ):
        assert "is due" in _request(settings, prompt)
    _request(settings, "Add private note to my garden list due Friday", cid="other")
    today = _request(settings, "What's due today?")
    friday = _request(settings, "What's due Friday?")
    this_week = _request(settings, "What's due this week?")
    assert "seedlings" in today and "tray" not in today
    assert "tray" in friday and all(name not in friday for name in ("trowel", "private note", "seedlings"))
    assert all(name in this_week for name in ("seedlings", "tray", "trowel"))
    assert all(name not in this_week for name in ("compost", "expired tags", "private note"))
    assert "compost" in _request(settings, "What's due next week?")


def test_upgrades_legacy_items_without_changing_plain_lists(settings, monkeypatch):
    from hearth_nb.store import migrate

    versions = migrate._MIGRATIONS_BY_VERSION
    with monkeypatch.context() as legacy:
        legacy.setattr(migrate, "_MIGRATIONS_BY_VERSION", {n: fn for n, fn in versions.items() if n <= 10})
        store = get_lists_store()
        assert store.add_items(chat_id="synthetic", list_name="garden", items=["rake", "shovel"]) == (2, "garden")
    reset_lists_store_for_tests()
    reset_hearth_db_cache_for_tests()
    db = get_hearth_db(settings.data_dir).conn
    assert [tuple(row) for row in db.execute("SELECT item_text, due_date, due_at, checked_at FROM list_items")] == [
        ("rake", None, None, None), ("shovel", None, None, None),
    ]
    store = get_lists_store()
    assert store.remove_items(chat_id="synthetic", list_name="garden", items=["rake"]) == (1, "garden")
    assert store.clear_list(chat_id="synthetic", list_name="garden") == (1, "garden")


@pytest.mark.parametrize("ending, minutes", [("when it's due", 120), ("an hour before", 60)])
def test_reminder_fires_once_at_requested_instant(settings, monkeypatch, ending, minutes):
    asyncio.run(_run_reminder_clock(settings, monkeypatch, ending, minutes))


async def _run_reminder_clock(settings, monkeypatch, ending, minutes):
    from nanobot.cron import service as cron

    now = BASE
    sent = []

    def clock():
        return int(now.timestamp() * 1000)

    async def deliver(cid, body):
        sent.append((cid, body))

    monkeypatch.setattr(cron, "_now_ms", clock)
    svc = reminders.ReminderService(settings.data_dir, deliver=deliver, now_ms=clock, schedule_reminders=False)
    monkeypatch.setattr(reminders, "_ACTIVE", svc)
    await svc.start()
    try:
        prompt = f"Add seed packets to my garden list due today at noon and remind me {ending}"
        assert "Reminder set" in _request(settings, prompt)
        assert "Reminder set" in _request(settings, prompt)
        [row] = svc.store.list_pending()
        due = BASE + timedelta(minutes=minutes)
        assert datetime.fromisoformat(row.due_at_utc) == due
        assert row.list_item_id is not None
        assert len(svc._cron.list_jobs()) == 1
        now = due - timedelta(milliseconds=1)
        await svc._cron._run_timer()
        assert sent == []
        now = due
        await svc._cron._run_timer()
        assert sent == [("synthetic", "Reminder: seed packets (garden)")]
        assert svc.store.get(row.id).status == "fired"
    finally:
        await svc.stop()
    restarted = reminders.ReminderService(settings.data_dir, deliver=deliver, now_ms=clock, schedule_reminders=False)
    await restarted.start()
    try:
        await restarted._cron._run_timer()
        assert len(sent) == 1
    finally:
        await restarted.stop()


def test_list_reminders_coexist_with_recurring_reminder_snooze(settings, monkeypatch):
    from nanobot.cron import service as cron

    from hearth_nb.tools.reminders import _snooze

    async def run():
        now = BASE
        sent = []

        def clock():
            return int(now.timestamp() * 1000)

        async def deliver(cid, body):
            sent.append((cid, body))

        monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
        monkeypatch.setattr(cron, "_now_ms", clock)
        service = reminders.ReminderService(settings.data_dir, deliver=deliver, now_ms=clock)
        monkeypatch.setattr(reminders, "_ACTIVE", service)
        await service.start()
        try:
            noon = BASE + timedelta(hours=2)
            recurring, _ = await service.create_recurring(
                chat_id="synthetic", source_message_id="daily", text="inspect seedlings",
                rule="daily", due_local=noon, tz="UTC",
            )
            assert "Reminder set" in _request(
                settings, "Add seed packets to my garden list due today at noon and remind me when it's due",
            )
            linked, = [row for row in service.store.list_pending() if row.list_item_id is not None]
            now = noon
            await service._cron._run_timer()
            assert sorted(sent) == [
                ("synthetic", "Reminder: inspect seedlings"), ("synthetic", "Reminder: seed packets (garden)"),
            ]
            assert "Which reminder" in await _snooze(minutes=10, reminder_id=linked.id, _hearth_chat_id="synthetic")
            assert "Snoozed: inspect seedlings" in await _snooze(minutes=10, _hearth_chat_id="synthetic")
            now += timedelta(minutes=10)
            await service._cron._run_timer()
            assert sent[-1] == ("synthetic", "Reminder: inspect seedlings")
            assert len(sent) == 3
            assert service.store.get(recurring.id).status == "pending"
            assert service.store.get(linked.id).status == "fired"
        finally:
            await service.stop()

    asyncio.run(run())


@pytest.mark.parametrize("action", ["check", "clear", "remove"])
def test_reminders_cancel_when_item_is_finished_or_deleted(settings, action):
    assert "Reminder set" in _request(settings, "Add gloves to my garden list due Friday and remind me at 9am")
    store = get_lists_store()
    if action == "check":
        assert "Checked off" in _request(settings, "Check off gloves")
    elif action == "clear":
        assert store.clear_list(chat_id="synthetic", list_name="garden")[0] == 1
    else:
        assert store.remove_items(chat_id="synthetic", list_name="garden", items=["gloves"])[0] == 1
    assert reminders.get_reminder_service(settings, for_delivery=True).store.list_pending() == []


@pytest.mark.parametrize("tool_name", ["remove_from_list", "clear_list"])
def test_undo_list_deletion_restores_item_state_and_reminder_delivery(settings, monkeypatch, tool_name):
    from hearth_nb.tools.lists import named_list_tools

    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    assert "Reminder set" in _request(settings, "Add stakes to my Garden list due Friday and remind me at 9am")
    assert "Reminder set" in _request(settings, "Add gloves to my Garden list due Friday at 5pm and remind me at 9am")
    assert "Checked off" in _request(settings, "Check off gloves")
    db = get_hearth_db(settings.data_dir).conn

    def item_state():
        return [tuple(row) for row in db.execute(
            "SELECT item_text, list_label, created_at, due_date, due_at, checked_at FROM list_items ORDER BY item_text"
        )]

    def reminder_state():
        return [tuple(row) for row in db.execute(
            "SELECT r.id, r.source_message_id, r.due_at_utc, r.status, i.item_text FROM reminders r "
            "JOIN list_items i ON i.id=r.list_item_id ORDER BY i.item_text"
        )]

    before_items, before_reminders = item_state(), reminder_state()
    service = reminders.get_reminder_service(settings, for_delivery=True)
    [pending] = service.store.list_pending()
    service._cron.remove_system_job(f"hearth-rem-{pending.id}")
    tool = next(t for t in named_list_tools() if t.name == tool_name)
    reminders.set_reminder_turn_context(reminders.ReminderTurnContext("synthetic", "", source_message_id="delete"))
    try:
        result = asyncio.run(tool.execute(list_name="garden", items=["stakes", "gloves"]))
    finally:
        reminders.set_reminder_turn_context(None)
    assert "2 item(s)" in str(result)
    assert item_state() == []
    assert db.execute("SELECT count(*) FROM reminders").fetchone()[0] == 0
    assert undo_newest_action(chat_id="synthetic", data_dir=settings.data_dir).startswith("Undid")
    assert item_state() == before_items
    assert reminder_state() == before_reminders
    assert any(job.id == f"hearth-rem-{pending.id}" for job in service._cron.list_jobs())
    assert "Reminder set" in _request(settings, "Add stakes to my Garden list due Friday and remind me at 9am")
    assert reminder_state() == before_reminders


@pytest.mark.parametrize("tool_name", ["remove_from_list", "clear_list"])
@pytest.mark.parametrize("readded", ["MÈtres", "mètres", "metres"])
def test_undo_list_deletion_preserves_readded_item_and_its_reminder(settings, monkeypatch, tool_name, readded):
    from hearth_nb.tools.lists import named_list_tools

    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    assert "is due" in _request(settings, "Add stencil to my workshop list due Friday")
    assert "Reminder set" in _request(settings, "Add MÈtres to my workshop list due Friday at 5pm and remind me at 9am")
    service = reminders.get_reminder_service(settings, for_delivery=True)
    [old_reminder] = service.store.list_pending()
    service._cron.remove_system_job(f"hearth-rem-{old_reminder.id}")
    tool = next(t for t in named_list_tools() if t.name == tool_name)
    reminders.set_reminder_turn_context(reminders.ReminderTurnContext("synthetic", "", source_message_id="delete"))
    try:
        result = asyncio.run(tool.execute(list_name="workshop", items=["stencil", "MÈtres"]))
    finally:
        reminders.set_reminder_turn_context(None)
    assert "2 item(s)" in str(result)
    assert "Reminder set" in _request(settings, f"Add {readded} to my workshop list due Friday at noon and remind me at 11am")
    [new_reminder] = service.store.list_pending()
    assert new_reminder.id != old_reminder.id

    assert "couldn't undo" in undo_newest_action(chat_id="synthetic", data_dir=settings.data_dir)
    db = get_hearth_db(settings.data_dir).conn
    assert [tuple(row) for row in db.execute("SELECT item_text, due_at FROM list_items")] == [
        (readded, "2035-01-12T17:00:00+00:00"),
    ]
    assert service.store.list_pending() == [new_reminder]
    assert {job.id for job in service._cron.list_jobs()} == {f"hearth-rem-{new_reminder.id}"}


def test_moving_deadline_preserves_only_a_reminder_at_or_before_it(settings):
    assert "Reminder set" in _request(settings, "Add gloves to my garden list due Friday at 5pm and remind me at 9am")
    store = reminders.get_reminder_service(settings, for_delivery=True).store
    [original] = store.list_pending()
    assert "is due" in _request(settings, "Set gloves on my garden list due Friday at noon")
    assert store.list_pending() == [original]
    assert "is due" in _request(settings, "Set gloves on my garden list due Friday at 8am")
    assert store.list_pending() == []
    assert store.get(original.id).status == "canceled"


@pytest.mark.parametrize(
    "deadline, expected",
    [
        ("Friday at 4pm and remind me at 5pm", "at or before"),
        ("Friday and remind me when it's due", "What date and time"),
        ("2035-03-11 at 2:30am", "does not exist"),
        ("2035-11-04 at 1:30am", "happens twice"),
        ("02/03/2035", "Which date"),
    ],
)
def test_unspecified_or_invalid_timing_leaves_list_untouched(settings, deadline, expected):
    reply = _request(settings, f"Add stakes to my garden list due {deadline}")
    assert expected in reply
    assert get_lists_store().items_for_list(chat_id="synthetic", list_name="garden")[0] == []


def test_default_off_keeps_plain_item_view(settings, monkeypatch):
    assert "is due" in _request(settings, "Add stakes to my garden list due Friday")
    assert "Checked off" in _request(settings, "Check off stakes")
    monkeypatch.delenv(FLAG)
    from hearth_nb.turn.handlers.list_read import read_list_reply

    assert read_list_reply(chat_id="synthetic", list_name="garden") == "Your garden list has:\n- stakes"


@pytest.mark.parametrize("items", [
    ["'milk, eggs and bread due by Friday'"],
    ["‘milk, eggs and bread due by Friday’"],
    ["'milk, eggs and bread due by Friday'", "parents' anniversary gift"],
    ["'90s hits playlist", "parents' anniversary gift"],
])
def test_hea469_chat_preserves_structured_boundaries(settings, monkeypatch, items):
    from hearth_nb.eval_recorded_reply import EvalRecordedStep, arm_eval_script, reset_eval_script

    monkeypatch.setenv("HEARTH_EGRESS_EVAL_MODE", "1")
    token = arm_eval_script([
        EvalRecordedStep(tool_name="add_to_list", tool_arguments={"list_name": "shopping", "items": items}),
        EvalRecordedStep(content="Added to your shopping list."),
    ])
    try:
        prompt = f"Add {' and '.join(items)} to my shopping list"
        asyncio.run(chat(prompt, settings=settings, chat_id="synthetic"))
    finally:
        reset_eval_script(token)
    db = get_hearth_db(settings.data_dir).conn
    assert [tuple(row) for row in db.execute(
        "SELECT chat_id, list_key, item_text, due_date, due_at FROM list_items ORDER BY id"
    )] == [("synthetic", "shopping", item, None, None) for item in items]


@pytest.mark.parametrize("enabled, expected", [
    ("1", ["mac and cheese", "tea", "coffee"]),
    ("0", ["mac", "cheese", "tea", "coffee"]),
])
def test_hea469_only_structured_add_is_atomic(settings, monkeypatch, enabled, expected):
    from hearth_nb.tools.lists import named_list_tools

    monkeypatch.setenv(FLAG, enabled)
    tool = next(t for t in named_list_tools() if t.name == "add_to_list")
    asyncio.run(tool.execute(
        list_name="shopping", items=[" mac and cheese ", "MAC AND CHEESE", "", "tea"], item="Tea and coffee"
    ))
    db = get_hearth_db(settings.data_dir).conn
    assert [row[0] for row in db.execute("SELECT item_text FROM list_items ORDER BY id")] == expected


@pytest.mark.parametrize("item", ["'90s hits playlist", "parents' anniversary gift", "Mom’s gift"])
def test_hea469_ordinary_apostrophe_add_stays_simple(settings, item):
    reply = asyncio.run(chat(f"Add {item} to my to-dos", settings=settings, chat_id="synthetic"))
    assert reply == f"Added {item} to your to-dos list."
    assert get_lists_store().items_for_list(chat_id="synthetic", list_name="to-dos")[0] == [item]
