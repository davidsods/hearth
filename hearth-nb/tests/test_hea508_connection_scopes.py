"""Synthetic HEA-508 contract, with live OS APIs replaced at their boundaries."""

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from hearth_nb import calendar_read, connection_scopes
from hearth_nb.app import load_settings
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.file_read_turn import try_file_read_turn
from hearth_nb.mail import runtime
from hearth_nb.send.backend import recording_backend
from hearth_nb.tools.file_search import expand_search_roots, path_allowed_for_read
from hearth_nb.tools.outbound_send import SendOutboundMessageTool
from hearth_nb.tools.registry import wrap_tool

ROOT = Path(__file__).resolve().parents[2]
DATA = yaml.safe_load((ROOT / "evals/features/hea508-mac-connection-scopes.yaml").read_text())["cases"][0]["metadata"]


def mailbox(account_index, path_index):
    account = DATA["accounts"][account_index]
    return {"account": account["id"], "label": account["label"], "path": DATA["mailbox_paths"][path_index]}


@pytest.fixture
def configure(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(calendar_read, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setenv("HEARTH_FILE_SEARCH_ROOTS", str(tmp_path))

    def write(**scopes):
        (tmp_path / "connection-scopes.json").write_text(json.dumps(scopes))

    return write


@pytest.fixture
def synthetic_mail(monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed to execute the synthetic JXA boundary")
    real_run = subprocess.run
    access = {"allowed": True, "missing": False}
    search_calls = []
    query = 'Boîte 📬 "quoted" \\ path'
    subject = "Synthetic itinerary"
    stub = """
    function syntheticMail() {
      if (!fixture.access.allowed) throw new Error('Not authorized (-1743)');
      function messages(id) {
        return [{id: () => id, sender: () => 'Synthetic', subject: () => fixture.subject + ' ' + fixture.query,
                 dateReceived: () => new Date(), readStatus: () => true, content: () => 'Body ' + id}];
      }
      function box(name, contents, children = []) {
        return {name: () => name, mailboxes: () => children, messages: contents};
      }
      return {
        accounts: () => fixture.accounts.map((account, i) => ({
          id: () => account.id,
          enabled: () => true,
          mailboxes: () => fixture.paths.map(([parent, child], j) =>
            box(parent, () => { throw new Error('Parent message access'); },
              i === 0 && j === 0 && fixture.access.missing ? [] :
                [box(child, () => messages(String((i + 1) * 100 + j))) ]))
        })),
        get mailboxes() { throw new Error('Unscoped mailbox access'); }
      };
    }
    """

    def invoke(args, **kwargs):
        assert args[:4] == ["osascript", "-l", "JavaScript", "-e"]
        fixture = dict(accounts=DATA["accounts"], paths=DATA["mailbox_paths"],
                       access=access, query=query, subject=subject)
        script = args[4].replace("Application('Mail')", "syntheticMail()") + stub
        assert "Application(" not in script
        script += "\nvar fixture = " + json.dumps(fixture) + ";"
        private_input = kwargs.get("input")
        if private_input is not None:
            search_calls.append((args, dict(kwargs.get("env", os.environ))))
            assert len(args) == 5, "Mail lookup put private JSON in argv"
            request = json.loads(private_input)
            assert "query" not in request or (request["query"], request["subject"]) == (query, subject)
            if sys.platform == "darwin":
                proc = real_run([*args[:4], script], **kwargs)
            else:
                script += """
                function readSearchInput() { return require('fs').readFileSync(0, 'utf8'); }
                console.log(run([]));
                """
                proc = real_run([node, "-e", script], **kwargs)
            if proc.returncode:
                # A process may include request data in its diagnostics.
                proc.stderr += private_input
            return proc
        script += "\nconsole.log(run([process.argv[1]]));"
        return real_run([node, "-e", script, args[5]], **kwargs)

    monkeypatch.setattr(subprocess, "run", invoke)
    return access, search_calls, query, subject


def test_mail_lists_searches_and_reads_only_the_exact_selection(configure, synthetic_mail, caplog):
    caplog.set_level(logging.DEBUG)
    access, search_calls, query, subject = synthetic_mail
    configure(email=mailbox(0, 0))
    assert runtime.list_recent_mail().messages[0].message_id == "100"
    result = runtime.search_mail(query=query, subject=subject)
    assert [(row.message_id, row.subject) for row in result.messages] == [
        ("100", f"{subject} {query}")
    ]
    assert runtime.read_mail_message(message_id="100").messages[0].body == "Body 100"
    assert "selected" in runtime.read_mail_message(message_id="200").detail
    access["missing"] = True
    missing = runtime.search_mail(query=query, subject=subject)
    assert not missing.messages and missing.detail == connection_scopes.MAIL_MISSING
    configure(email=mailbox(1, 1))
    assert runtime.list_recent_mail().messages[0].message_id == "201"
    assert "outside" in runtime.list_recent_mail(mailbox="Projects › Inbox").detail
    assert "selected" in runtime.read_mail_message(message_id="100").detail
    access["allowed"] = False
    denied = runtime.search_mail(query=query, subject=subject)
    assert not denied.messages and "Automation" in denied.detail
    assert search_calls
    diagnostics = caplog.text + missing.detail + denied.detail
    for argv, env in search_calls:
        for marker in ("Boîte", subject, DATA["accounts"][0]["id"], DATA["accounts"][1]["id"],
                       *(part for path in DATA["mailbox_paths"] for part in path)):
            assert marker not in " ".join(argv)
            assert all(marker not in key and marker not in value for key, value in env.items())
            assert marker not in diagnostics
    configure()
    assert runtime.list_recent_mail().detail == connection_scopes.MAIL_MISSING


def test_calendar_query_uses_only_the_selected_id(configure, monkeypatch):
    first, second = (calendar["id"] for calendar in DATA["calendars"])
    known = {first: object(), second: object()}
    seen = []
    store = SimpleNamespace(
        calendarWithIdentifier_=known.get,
        predicateForEventsWithStartDate_endDate_calendars_=lambda s, e, calendars: seen.append(calendars),
        eventsMatchingPredicate_=lambda _: [],
    )
    authorization = [3]
    monkeypatch.setitem(sys.modules, "EventKit", SimpleNamespace(EKEventStore=SimpleNamespace(
        authorizationStatusForEntityType_=lambda _: authorization[0],
        alloc=lambda: SimpleNamespace(init=lambda: store),
    )))
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(
        NSDate=SimpleNamespace(dateWithTimeIntervalSince1970_=float),
    ))
    now = datetime.now(timezone.utc)
    backend = calendar_read.EventKitCalendarBackend()
    configure(calendar=DATA["calendars"][1])
    assert backend.list_events(start=now, end=now).permission == "granted"
    for status in (4, 2, 0):
        authorization[0] = status
        assert backend.list_events(start=now, end=now).permission == "denied"
    authorization[0] = 3
    selected = known.pop(second)
    assert "Connections" in backend.list_events(start=now, end=now).detail
    assert seen == [[selected]]


def test_folders_reject_symlink_removal_move_and_replacement(configure, tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "1")

    def read(path):
        async def run():
            return await try_file_read_turn(f"read {path}", settings=load_settings(), chat_id="123")
        return asyncio.run(run()).reply

    first, second = (tmp_path / name for name in DATA["folder_names"])
    for folder in (first, second):
        folder.mkdir()
        (folder / "example.txt").write_text("synthetic content")
    link = second / "escape.txt"
    link.symlink_to(first / "example.txt")
    def grant(folder):
        info = folder.stat()
        return dict(path=str(folder.resolve()), device=info.st_dev, inode=info.st_ino)
    configure(folders=[grant(first), grant(second)])
    assert len(expand_search_roots()) == 2
    saved = grant(second)
    configure(folders=[saved])
    assert path_allowed_for_read(link, expand_search_roots()) is None
    assert "Connections" in read(first / "example.txt")
    assert "Connections" in read(link)
    second.rename(tmp_path / "moved")
    second.mkdir()
    assert expand_search_roots() == []
    assert "Connections" in read(tmp_path / "moved/example.txt")


def test_disconnect_pauses_at_next_run_in_owning_chat(tmp_path):
    from hearth_nb_dev.eval.connection_scope_fixture import run_connection_scope_fixture

    notice = asyncio.run(run_connection_scope_fixture(tmp_path, DATA["connection_scope_eval_fixture"]))
    assert notice == "Scheduled check paused (daily). " + connection_scopes.MAIL_MISSING


@pytest.mark.parametrize("failure", ["message", "mailbox_argument", "process", "mailbox", "authorization"])
def test_mail_routine_pauses_only_for_an_unavailable_connection(configure, tmp_path, monkeypatch, failure):
    from hearth_nb.scheduled_tasks.runner import ScheduledRunResult
    from hearth_nb.scheduled_tasks.service import ScheduledTaskService
    from hearth_nb.scheduled_tasks.store import ScheduledJob
    from hearth_nb.secret_redaction import redact_secrets, register_exact_secret

    configure(email=mailbox(0, 0))
    now = datetime(2026, 1, 2, 8, tzinfo=timezone.utc).timestamp()
    should_pause = failure in {"mailbox", "authorization"}
    schedule = "daily synthetic-schedule-secret" if should_pause else "daily"
    register_exact_secret("synthetic-schedule-secret")
    sent = []

    def invoke(*args, **kwargs):
        if failure == "mailbox_argument":
            pytest.fail("Out-of-scope mailbox arguments should be rejected before invoking Mail")
        if failure == "process":
            return SimpleNamespace(returncode=1, stdout="", stderr="synthetic script error")
        if failure == "authorization":
            return SimpleNamespace(returncode=1, stdout="", stderr="Not authorized (-1743)")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"error": f"{failure}_not_found"}), stderr="")

    monkeypatch.setattr(runtime.subprocess, "run", invoke)

    async def run(job):
        if failure == "mailbox_argument":
            result = runtime.list_recent_mail(mailbox="Outside")
        else:
            result = runtime.read_mail_message(message_id="missing")
        assert result.permission == "denied"
        return ScheduledRunResult("Mail check finished", False)

    async def deliver(chat, body):
        sent.append((chat, body))

    service = ScheduledTaskService(tmp_path, runner=run, deliver=deliver, clock=lambda: now)
    created = int((now - 3600) * 1000)
    job = service._store.add("123", ScheduledJob(
        id="", chat_id="123", cron_expr="0 8 * * *", schedule_text=schedule,
        request_text="Check synthetic mail", tz="UTC", last_fired_slot_ms=None,
        created_at_ms=created, updated_ms=created,
    ), now_ms=created)
    if failure == "authorization":
        register_exact_secret("Automation")
    asyncio.run(service.tick())
    if should_pause:
        assert service._store.get(job.id).paused_until_ms == -1
        reason = connection_scopes.MAIL_MISSING if failure == "mailbox" else runtime._mail_denied_copy()
        assert sent == [("123", redact_secrets(f"Scheduled check paused ({schedule}). {reason}"))]
    else:
        assert service._store.get(job.id).paused_until_ms is None
        assert sent == [("123", f"Scheduled ({schedule}):\nMail check finished")]


def test_narrowed_folder_grant_ranks_only_current_cached_files(configure, tmp_path):
    from hearth_nb.documents.file_index import SearchMyFiles, index_folder, open_index, search_indexed_passages

    class Embedder:
        def embed(self, texts, *, query=False):
            return [[1.0, 0.0] for _ in texts]

    def grant(folder):
        info = folder.stat()
        configure(folders=[dict(path=str(folder), device=info.st_dev, inode=info.st_ino)])

    parent = tmp_path.resolve() / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    old = child / "replaced.txt"
    current = child / "current.txt"
    old.write_text("Old synthetic document.")
    current.write_text("Current synthetic document.")
    (parent / "outside.txt").write_text("Outside synthetic document.")
    grant(parent)
    with open_index(tmp_path) as db:
        embedder = Embedder()
        assert index_folder(db, str(parent), embedder) == "Indexed 3 readable files."
        grant(child)
        replacement = child / "replacement.txt"
        replacement.write_text("New synthetic document.")
        replacement.replace(old)

        assert [p.path for p in SearchMyFiles(db, embedder).execute({"query": "document"})] == [str(current)]
        passages, skipped = search_indexed_passages(db, "document")
        assert [p.path for p in passages] == [str(current)]
        assert skipped


def test_flag_off_local_read_omits_absolute_source(configure, tmp_path, monkeypatch):
    from hearth_nb.document_memory import document_memory_store

    # The unscoped read is now available only with an explicit opt-out.
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "1")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")
    source = tmp_path / "readme.txt"
    source.write_text("The synthetic launch color is blue.")
    info = tmp_path.stat()
    configure(folders=[dict(path=str(tmp_path.resolve()), device=info.st_dev, inode=info.st_ino)])
    turn = asyncio.run(try_file_read_turn(f"read {source}", settings=load_settings(), chat_id="123"))
    assert "blue" in turn.view.excerpt
    store = document_memory_store(tmp_path)
    row = store._conn.execute("SELECT body_json FROM thread_documents WHERE chat_id = ?", ("123",)).fetchone()
    assert "local_source" not in json.loads(row["body_json"])


def test_fallback_search_and_cached_document_follow_scope(configure, tmp_path, monkeypatch):
    from hearth_nb.document_memory import document_memory_store
    from hearth_nb.documents.prompt import prepare_document_view
    from hearth_nb.tools.local import SearchLocalFilesTool

    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "1")
    selected = tmp_path / "selected"
    selected.mkdir()
    source = selected / "scope-note.txt"
    source.write_text("The synthetic release color is cobalt.")
    outside = tmp_path / "outside-scope-note.txt"
    outside.write_text("Private fixture")
    (selected / "linked-scope-note.txt").symlink_to(outside)
    (selected / "scope-note.env").write_text("Private fixture")
    info = selected.stat()
    configure(folders=[dict(path=str(selected.resolve()), device=info.st_dev, inode=info.st_ino)])

    search = SearchLocalFilesTool()
    assert asyncio.run(search.execute(query="scope-note")) == str(source)
    settings = load_settings()
    first = asyncio.run(try_file_read_turn(f"read {source}", settings=settings, chat_id="123"))
    assert "cobalt" in first.view.excerpt
    store = document_memory_store(tmp_path)
    args = dict(num_ctx=settings.ollama_num_ctx, just_ingested=False, attach_already_verified=True)
    assert prepare_document_view(store, "123", "What color?", **args) is not None
    store.upsert_thread_document("legacy", file_key="localfile-legacy", filename=source.name,
                                 kind="text", segments=["Old cached excerpt."], chars_total=19, pages_total=1)
    assert prepare_document_view(store, "legacy", "What color?", **args) is None

    configure()
    assert "Connections" in asyncio.run(search.execute(query="scope-note"))
    assert prepare_document_view(store, "123", "What color?", **args) is None
    assert asyncio.run(try_file_read_turn("read the next part", settings=settings, chat_id="123")) is None


def test_briefing_only_uses_selected_calendar(configure, monkeypatch):
    from hearth_nb.briefing.content import _calendar
    from hearth_nb.google import api

    monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "1")
    monkeypatch.setattr(calendar_read, "_TEST_BACKEND", SimpleNamespace(
        list_events=lambda **kwargs: calendar_read.CalendarListResult((), "granted"),
    ))
    monkeypatch.setattr(api, "list_google_calendar_events", lambda **kwargs: pytest.fail("Google read bypassed scopes"))
    now = datetime.now(timezone.utc)
    assert _calendar(now, now) == ([], None)


def test_runtime_publishes_effective_config(tmp_path, monkeypatch):
    import os

    db_path = tmp_path / "custom.db"
    marker = tmp_path / "connection-scopes-runtime.json"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_LAUNCH_AGENT_LABEL", "com.hearth.nb-test")
    connection_scopes.publish_runtime()
    assert not marker.exists()
    monkeypatch.setenv("HEARTH_LAUNCH_AGENT_LABEL", "com.hearth.nb")
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(db_path))
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
    connection_scopes.publish_runtime()
    assert json.loads(marker.read_text()) == [str(os.getpid()), str(db_path)]
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    connection_scopes.publish_runtime()
    assert json.loads(marker.read_text()) == []


def test_engine_publishes_scope_service_with_safe_defaults(tmp_path, monkeypatch):
    dataset = ROOT / "evals/features/hea714-connections-scope-service-ready.yaml"
    case, = yaml.safe_load(dataset.read_text())["cases"]
    scope = case["metadata"]["scope_service"]
    marker = tmp_path / "connection-scopes-runtime.json"
    selections = tmp_path / "connection-scopes.json"
    database = tmp_path / scope["database"]
    folder = tmp_path / scope["folder"]
    folder.mkdir()
    document = folder / "notes.txt"
    document.write_text("Synthetic project notes.")
    calendar_id = scope["calendar"]["id"]
    for key, value in {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path),
        "HEARTH_DATA_DIR": str(tmp_path),
        "HEARTH_LAUNCH_AGENT_LABEL": "com.hearth.nb",
        "HEARTH_HEARTH_DB": str(database),
        "HEARTH_NB_TEST_DAEMON": "1",
        "HEARTH_TEST_BOT_TOKEN": "12345:synthetic",
        "HEARTH_ALLOWED_TEST_BOT_IDS": "12345:hearth_test_davidsods_bot",
        "HEARTH_NB_KEYCHAIN_DATA_PROTECTION": "0",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:9/v1",
        "HEARTH_INSTALL_RAM_GB": "32",
    }.items():
        monkeypatch.setenv(key, value)
    for key in ("HEARTH_NB_CONNECTION_SCOPES", "HEARTH_NB_TOKEN_FILE", "HEARTH_TEST_BOT_USERNAME",
                "HEARTH_NB_MAIL_FIXTURE", "HEARTH_NB_RESEARCH_FIXTURE"):
        monkeypatch.delenv(key, raising=False)

    # A real engine starts in a fresh interpreter, including the import guard.
    startup = """
import asyncio
import subprocess
from io import BytesIO
from unittest.mock import patch

from telegram.request import HTTPXRequest
from hearth_nb.channels.telegram import run_telegram_bot


class ReachedTelegram(BaseException):
    pass


def get_me(url, **kwargs):
    assert url == "https://api.telegram.org/bot12345:synthetic/getMe"
    return BytesIO(b'{"ok":true,"result":{"id":12345,"username":"hearth_test_davidsods_bot"}}')


def read_defaults(args, **kwargs):
    assert args[0] == "/usr/bin/defaults"
    return subprocess.CompletedProcess(args, 1, "", "")


async def telegram_request(self, url, method, **kwargs):
    assert url == "https://api.telegram.org/bot12345:synthetic/getMe"
    raise ReachedTelegram


with (
    patch("urllib.request.urlopen", get_me),
    patch("subprocess.run", read_defaults),
    patch.object(HTTPXRequest, "do_request", telegram_request),
):
    try:
        asyncio.run(run_telegram_bot())
    except ReachedTelegram:
        pass
    else:
        raise RuntimeError("The engine exited before reaching Telegram")
"""

    def start_and_check(*, published):
        env = {**os.environ, "PYTHONPATH": str(ROOT / "hearth-nb/src")}
        with subprocess.Popen(
            [sys.executable, "-c", startup], cwd=tmp_path, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as engine:
            try:
                _, stderr = engine.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                engine.kill()
                engine.communicate()
                raise
            assert engine.returncode == 0, stderr
            expected = [str(engine.pid), str(database)] if published else []
            assert json.loads(marker.read_text()) == expected

    def mail_service(args, **kwargs):
        assert args[:2] == ["osascript", "-l"]
        return subprocess.CompletedProcess(args, 0, '{"messages":[{"id":"fixture-message"}]}', "")

    store = SimpleNamespace(
        calendarWithIdentifier_={calendar_id: object()}.get,
        predicateForEventsWithStartDate_endDate_calendars_=lambda *args: object(),
        eventsMatchingPredicate_=lambda _: [],
    )
    monkeypatch.setitem(sys.modules, "EventKit", SimpleNamespace(EKEventStore=SimpleNamespace(
        authorizationStatusForEntityType_=lambda _: 3,
        alloc=lambda: SimpleNamespace(init=lambda: store),
    )))
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(
        NSDate=SimpleNamespace(dateWithTimeIntervalSince1970_=float),
    ))

    def read_sources():
        # Emulate the macOS host only while querying its two faked native services.
        with monkeypatch.context() as host:
            host.setattr(sys, "platform", "darwin")
            host.setattr(subprocess, "run", mail_service)
            now = datetime.now(timezone.utc)
            calendar = calendar_read.EventKitCalendarBackend().list_events(start=now, end=now)
            return calendar, runtime.list_recent_mail()

    start_and_check(published=True)
    calendar, mail = read_sources()
    assert (calendar.permission, calendar.events) == ("denied", ())
    assert "Choose a Mac calendar in Connections" in calendar.detail
    assert (mail.permission, mail.messages) == ("denied", ())
    assert "Choose a mailbox in Connections" in mail.detail
    assert path_allowed_for_read(document, [tmp_path]) is None
    assert not selections.exists()

    info = folder.stat()
    selections.write_text(json.dumps({
        "calendar": scope["calendar"],
        "email": scope["email"],
        "folders": [{"path": str(folder), "device": info.st_dev, "inode": info.st_ino}],
    }))
    saved = selections.read_bytes()
    marker.unlink()
    start_and_check(published=True)
    assert selections.read_bytes() == saved
    calendar, mail = read_sources()
    assert calendar.permission == mail.permission == "granted"
    assert [row.message_id for row in mail.messages] == ["fixture-message"]
    assert path_allowed_for_read(document, [tmp_path]) == document

    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    start_and_check(published=False)
    assert selections.read_bytes() == saved


def test_read_access_never_approves_send(configure, synthetic_mail, tmp_path, monkeypatch):
    configure(email=mailbox(0, 0))
    assert runtime.list_recent_mail().permission == "granted"
    monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    backend = recording_backend()
    backend.reset()
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
    tool = wrap_tool(SendOutboundMessageTool(), gate=gate, chat_id="123")
    reply = asyncio.run(tool.execute(channel="email", recipient="a@example.test", text="Synthetic draft"))
    assert "yes" in reply.lower()
    assert not backend.sent_by_key


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
def test_swift_store_reopens_scope_across_processes(tmp_path):
    app = ROOT / "HearthApp"
    binary = tmp_path / "scope-checks"
    # Use the real permission status type and adapters, with the Xcode app entry point omitted.
    phases = (app / "Hearth.xcodeproj/project.pbxproj").read_text().split("/* Begin PBXSourcesBuildPhase section */")[1]
    sources = set(phases.split("/* End PBXSourcesBuildPhase section */")[0].split())
    subprocess.run(["swiftc", "-swift-version", "5", "-whole-module-optimization",
                    "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
                    str(app / "Verification/ConnectionScopeChecks.swift"),
                    *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
                      if path.name in sources and path.name != "HearthApp.swift")], check=True, timeout=180)
    for name in DATA["folder_names"]:
        (tmp_path / name).mkdir()
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps(DATA))
    for action in ("select", "change", "recheck"):
        subprocess.run([str(binary), action, str(tmp_path), str(fixture)], check=True, timeout=20)

def test_calendar_undo_checks_selected_calendar_before_reading_or_mutating(configure, monkeypatch):
    from hearth_nb import calendar_undo, calendar_write

    first, second = DATA["calendars"]
    reads: list[str] = []

    class GuardedEvent:
        def __init__(self, calendar_id, title):
            self._calendar_id = calendar_id
            self._title = title

        def calendar(self):
            return SimpleNamespace(
                calendarIdentifier=lambda: self._calendar_id,
                title=lambda: "Synthetic",
            )

        def title(self):
            reads.append("title")
            return self._title

        def notes(self):
            reads.append("notes")
            return "private notes"

        def location(self):
            reads.append("location")
            return "private place"

        def structuredLocation(self):
            return None

        def startDate(self):
            return SimpleNamespace(timeIntervalSince1970=lambda: 1_767_312_000.0)

        def endDate(self):
            return SimpleNamespace(timeIntervalSince1970=lambda: 1_767_315_600.0)

        def isAllDay(self):
            return False

        def URL(self):
            return ""

        def alarms(self):
            return []

        def attendees(self):
            return []

        def hasRecurrenceRules(self):
            return False

    events = {"evt-out": GuardedEvent(second["id"], "Outside event")}
    store = SimpleNamespace(eventWithIdentifier_=events.get)
    monkeypatch.setitem(sys.modules, "EventKit", SimpleNamespace(EKEventStore=SimpleNamespace(
        authorizationStatusForEntityType_=lambda _: 3,
        alloc=lambda: SimpleNamespace(init=lambda: store),
    )))
    backend = calendar_write.EventKitCalendarWriteBackend()
    configure(calendar=first)
    assert backend.get_event("evt-out") is None
    assert reads == []

    configure(calendar=second)
    visible = backend.get_event("evt-out")
    assert visible is not None and visible["title"] == "Outside event"
    assert "title" in reads and "notes" in reads and "location" in reads

    class ScopedBackend:
        def __init__(self):
            self.reads = 0
            self.deleted = False
            self.updated = False
            self.calendar_id = second["id"]

        def get_event(self, event_id):
            self.reads += 1
            if not connection_scopes.permits_calendar(self.calendar_id):
                return None
            return {
                "title": "Outside event",
                "start": 1.0,
                "end": 2.0,
                "location": "private place",
                "notes": "private notes",
                "calendar": "Other",
                "calendar_id": self.calendar_id,
            }

        def delete_event(self, event_id):
            self.deleted = True
            return True

        def update_event(self, event_id, request):
            self.updated = True
            return calendar_write.CalendarWriteOutcome(True, "updated", event_id=event_id)

    fake = ScopedBackend()
    monkeypatch.setattr(calendar_write, "_backend", lambda: fake)
    monkeypatch.setattr(calendar_undo, "undo_enabled", lambda: True)
    monkeypatch.setattr(calendar_write, "nb_calendar_write_enabled", lambda: True)
    configure(calendar=first)
    after = {
        "title": "Outside event",
        "start": 1.0,
        "end": 2.0,
        "location": "private place",
        "notes": "private notes",
        "calendar": "Other",
        "calendar_id": second["id"],
    }
    consumed, reply = calendar_undo.undo_calendar(
        "calendar_create", {"title": "Outside event"},
        {"event_id": "evt-out", "after": after, "before": None},
        chat_id="123",
    )
    assert consumed and not fake.deleted and "private" not in reply
    assert "Outside event" not in reply or "can't" in reply.lower() or "Nothing was changed" in reply

    # Selection changes after the first in-scope read: mutation must recheck and refuse.
    fake.calendar_id = first["id"]
    configure(calendar=first)
    original_get = fake.get_event

    def flip_after_first(event_id):
        result = original_get(event_id)
        fake.calendar_id = second["id"]
        return result

    fake.get_event = flip_after_first
    consumed, reply = calendar_undo.undo_calendar(
        "calendar_create", {"title": "Outside event"},
        {"event_id": "evt-out", "after": {**after, "calendar_id": first["id"]}, "before": None},
        chat_id="123",
    )
    assert consumed and not fake.deleted


def test_failed_pause_notice_omits_schedule_text_and_retry_promise(configure, tmp_path, monkeypatch):
    from hearth_nb.scheduled_tasks.runner import ScheduledRunResult
    from hearth_nb.scheduled_tasks.service import ScheduledTaskService
    from hearth_nb.scheduled_tasks.store import ScheduledJob

    configure(email=mailbox(0, 0))
    now = datetime(2026, 1, 2, 8, tzinfo=timezone.utc).timestamp()
    schedule = "daily private-schedule-phrase"
    sent = []

    async def run(job):
        connection_scopes.denied(connection_scopes.MAIL_MISSING)
        return ScheduledRunResult("Mail check finished", False)

    async def deliver(chat, body):
        sent.append((chat, body))
        raise RuntimeError("delivery failed")

    service = ScheduledTaskService(tmp_path, runner=run, deliver=deliver, clock=lambda: now)
    created = int((now - 3600) * 1000)
    job = service._store.add("123", ScheduledJob(
        id="", chat_id="123", cron_expr="0 8 * * *", schedule_text=schedule,
        request_text="Check synthetic mail", tz="UTC", last_fired_slot_ms=None,
        created_at_ms=created, updated_ms=created,
    ), now_ms=created)
    asyncio.run(service._fire(job))
    assert service._store.get(job.id).paused_until_ms == -1
    assert sent == [("123", f"Scheduled check paused ({schedule}). {connection_scopes.MAIL_MISSING}")]
    assert all("next time" not in body for _, body in sent)
    assert all("couldn't run" not in body for _, body in sent)



def _scope_request(**fields):
    from hearth_nb.calendar_write import CalendarWriteRequest

    values = dict(
        start=datetime(2027, 1, 8, 10, tzinfo=timezone.utc),
        end=datetime(2027, 1, 8, 11, tzinfo=timezone.utc),
        title="Synthetic dentist",
    )
    values.update(fields)
    return CalendarWriteRequest(**values)


def test_calendar_writes_stay_inside_the_selected_calendar(configure, tmp_path, monkeypatch):
    from hearth_nb import calendar_write as cw
    from hearth_nb.calendar_event_registry import reset_calendar_event_registry_for_tests, store_calendar_event

    first, second = DATA["calendars"]
    reads: list[str] = []
    saved: list[str] = []
    removed: list[str] = []

    class Cal:
        def __init__(self, ident, title):
            self._ident = ident
            self._title = title

        def calendarIdentifier(self):
            return self._ident

        def title(self):
            return self._title

    selected = Cal(first["id"], "Work")
    other = Cal(second["id"], "Home")

    class Event:
        def __init__(self, calendar, title):
            self._calendar = calendar
            self._title = title

        def calendar(self):
            return self._calendar

        def title(self):
            reads.append("title")
            return self._title

        def setTitle_(self, value):
            self._title = value

        def setStartDate_(self, value):
            return None

        def setEndDate_(self, value):
            return None

        def setLocation_(self, value):
            return None

        def setNotes_(self, value):
            return None

        def setCalendar_(self, value):
            self._calendar = value

        def eventIdentifier(self):
            return "evt-new"

    outside = Event(other, "Outside title")
    inside = Event(selected, "Inside title")
    events = {"evt-out": outside, "evt-in": inside}

    class Store:
        def calendarsForEntityType_(self, _kind):
            return [selected, other]

        def defaultCalendarForNewEvents(self):
            return other

        def eventWithIdentifier_(self, event_id):
            return events.get(event_id)

        def saveEvent_span_error_(self, event, _span, _err):
            saved.append(event.calendar().calendarIdentifier())
            return True, None

        def removeEvent_span_error_(self, event, _span, _err):
            removed.append(event)
            return True, None

    store = Store()
    monkeypatch.setitem(sys.modules, "EventKit", SimpleNamespace(
        EKEventStore=SimpleNamespace(
            authorizationStatusForEntityType_=lambda _: 3,
            alloc=lambda: SimpleNamespace(init=lambda: store),
        ),
        EKEvent=SimpleNamespace(eventWithEventStore_=lambda _store: Event(None, "Synthetic dentist")),
    ))
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(
        NSDate=SimpleNamespace(dateWithTimeIntervalSince1970_=float),
    ))
    monkeypatch.setattr(cw, "sys", SimpleNamespace(platform="darwin"))
    backend = cw.EventKitCalendarWriteBackend()
    configure(calendar=first)

    named = backend.create_event(_scope_request(calendar="Home"))
    unnamed = backend.create_event(_scope_request())
    assert not named.ok and not unnamed.ok and saved == []
    allowed = backend.create_event(_scope_request(calendar="Work"))
    assert allowed.ok and saved == [first["id"]]

    reads.clear()
    denied_update = backend.update_event("evt-out", _scope_request(title="Changed"))
    assert not denied_update.ok and "Outside title" not in denied_update.message
    assert reads == [] and outside._title == "Outside title"

    moved = backend.update_event("evt-in", _scope_request(calendar="Home", title="Moved"))
    assert not moved.ok and inside._calendar is selected and saved == [first["id"]]

    assert backend.delete_event("evt-out") is False and removed == []
    assert backend.delete_event("evt-in") is True and removed == [inside]
    assert backend.list_calendar_titles() == ("Work",)

    # Flag off keeps the previous unscoped write behavior.
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    assert backend.list_calendar_titles() == ("Home", "Work")
    assert backend.create_event(_scope_request()).ok

    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "1")
    fake = cw.FakeCalendarWriteBackend(calendar_titles=("Work", "Home"))
    fake._calendar_ids = {"Work": first["id"], "Home": second["id"]}
    cw.set_calendar_write_backend_for_tests(fake)
    reset_calendar_event_registry_for_tests()
    try:
        configure(calendar=first)
        created = fake.create_event(_scope_request(calendar="Work"))
        assert created.ok and created.event_id
        fake.event_calendars[created.event_id] = "Work"
        store_calendar_event(
            created.event_id,
            title="Synthetic dentist",
            start=datetime(2027, 1, 8, 10, tzinfo=timezone.utc),
            end=datetime(2027, 1, 8, 11, tzinfo=timezone.utc),
            calendar="Work",
        )
        reply = cw.execute_update_event(created.event_id, _scope_request(calendar="Home", title="Moved"))
        assert "Connections" in reply
        assert fake.event_calendars[created.event_id] == "Work"
        assert fake.events[created.event_id].title == "Synthetic dentist"

        outside_id = "evt-outside"
        fake.events[outside_id] = fake.events[created.event_id]
        fake.event_calendars[outside_id] = "Home"
        store_calendar_event(
            outside_id,
            title="Outside title",
            start=datetime(2027, 1, 8, 10, tzinfo=timezone.utc),
            end=datetime(2027, 1, 8, 11, tzinfo=timezone.utc),
            calendar="Home",
        )
        reply = cw.execute_update_event(outside_id, _scope_request(title="Changed"))
        assert "Connections" in reply and "Outside title" not in reply
        assert fake.events[outside_id].title == "Synthetic dentist"
        assert fake.delete_event(outside_id) is False
        assert fake.list_calendar_titles() == ("Work",)
        default_outside = cw.FakeCalendarWriteBackend(calendar_titles=("Home", "Work"))
        default_outside._calendar_ids = {"Home": second["id"], "Work": first["id"]}
        assert not default_outside.create_event(_scope_request()).ok
        assert default_outside.create_event(_scope_request(calendar="Work")).ok
        assert not default_outside.create_event(_scope_request(calendar="Home")).ok
    finally:
        cw.reset_calendar_write_backend_for_tests()
        reset_calendar_event_registry_for_tests()
