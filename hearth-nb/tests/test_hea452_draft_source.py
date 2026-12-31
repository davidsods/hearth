"""Synthetic HEA-452 eval twin using the real Telegram drafting entry point."""

import asyncio
import json
import sqlite3
from contextlib import closing
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from nanobot.bus.events import InboundMessage
from pypdf import PdfReader

from hearth_nb import document_memory, file_read_turn
from hearth_nb.app import load_settings
from hearth_nb.channels import telegram
from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents import draft, draft_turn
from hearth_nb.documents.draft_source import named_source_request
from hearth_nb.documents.ingest import ingest_inbound_document
from hearth_nb.documents.types import InboundDocument
from hearth_nb.notebook.runtime import notebook_backend_from_env
from hearth_nb.notebook.store import save_note, update_note_body
from hearth_nb.secret_redaction import register_exact_secret
from hearth_nb.tools import apple_notes

_CASES = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "evals/features/hea452-local-documents-draft-reply.yaml")
    .read_text()
)["cases"]
_CHOICE_CASES = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "evals/features/hea466-draft-source-choice-parsing.yaml")
    .read_text()
)["cases"]


@pytest.fixture
def boundary(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.delenv("HEA90_EVAL_MODEL", raising=False)
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv(draft.DOCUMENT_FLAG, "1")
    monkeypatch.delenv(draft.SOURCE_DRAFT_FLAG, raising=False)
    assert not draft.source_drafting_enabled()
    monkeypatch.setenv(draft.SOURCE_DRAFT_FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "1")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv(apple_notes.FLAG, "1")
    monkeypatch.setattr(file_read_turn, "_spotlight", lambda *_: [])
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_FILE_SEARCH_ROOTS", str(allowed))
    settings = load_settings()
    replies, uploads = [], []

    async def send(message):
        assert message.chat_id == "42" and not message.media
        replies.append(message.content)

    async def upload(*, chat_id, document, caption, **_):
        assert chat_id == 42
        uploads.append((caption, document.read()))

    channel = NS(_require_app=lambda: NS(bot=NS(send_document=upload)), send=send)

    async def turn(text, number=1, *, thread_id=None, transport=channel):
        message = InboundMessage(channel="telegram", sender_id="42", chat_id="42",
                                 content=text, metadata={"message_id": number, "message_thread_id": thread_id})
        await telegram._deliver_turn_body(
            transport, load_settings(), "", message, gate=NS(has_pending=lambda _: False),
            chat_id="42", meta=message.metadata, approval_user_id="42",
            integrity_out=[], prior_messages=None,
        )

    async def ingest(chat, key, name, body):
        path = tmp_path / f"{key}-{name}"
        path.write_text(body)
        result = await ingest_inbound_document(
            settings, document_memory_store(settings.data_dir), chat, "",
            InboundDocument(filename=name, file_key=key, path=path),
        )
        assert result.ok

    unexpected_chat = AsyncMock(side_effect=AssertionError("draft must stay on the tool-free path"))
    monkeypatch.setattr(telegram, "chat", unexpected_chat)
    apple_notes.set_apple_notes_fixture_for_tests([])
    yield NS(allowed=allowed, settings=settings, turn=turn, ingest=ingest,
             replies=replies, uploads=uploads)
    unexpected_chat.assert_not_awaited()
    apple_notes.reset_apple_notes_fixture_for_tests()


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_named_source(case, boundary, monkeypatch):
    b = boundary
    meta = case["metadata"]
    kind = meta.get("source_kind")
    fixture = meta.get("fixture", {})
    name, body = fixture.get("name"), fixture.get("body")
    fact = meta.get("fact")
    prompt = meta.get("telegram_prompt", case["inputs"]["prompt"])

    async def run():
        if kind in {"note", "ambiguous_note"}:
            store = notebook_backend_from_env(b.settings.data_dir)
            bodies = [body] if kind == "note" else [
                f"{name}: One plot is at Cedar Street.", f"{name}: {body}",
            ]
            for number, note_body in enumerate(bodies, start=1):
                assert save_note(
                    store, body=note_body, source_message_id=number, source_chat_id="42",
                )[1] == "created"
        elif kind == "file":
            (b.allowed / name).write_text(body)
        elif kind == "upload":
            await b.ingest("42", "first", name, body)
            await b.ingest("42", "newer", "different.md", "Unrelated current upload.")
            await b.ingest("99", "other-chat", name, "Other chat fixture.")
        elif kind == "apple":
            apple_notes.set_apple_notes_fixture_for_tests([
                {"id": "trail", "title": name, "body": body},
                {"id": "other", "title": "Other", "body": "Trail is listed here."},
            ])

        async def model(settings, request):
            if request["request"] == meta.get("follow_up"):
                assert fact in request["last_document"]["content_markdown"]
                assert request["last_document"]["format"] == "text"
                return draft.SourceDraftDecision(action="revise", document=draft.SourceDocumentArgs(
                    title="Test Draft", format="text", content_markdown=fact,
                ))
            assert fact and fact in request["quoted_source"]
            assert "Other chat fixture." not in request["quoted_source"]
            assert request["last_document"] is None
            assert request["named_source_format"] == meta.get("document_format", "text")
            content = fact if meta.get("document_format") else meta["mock_reply"]
            return draft.DraftDecision(action="create", document=draft.DocumentArgs(
                title="Test Draft", format="docx", content_markdown=content,
            ))

        mocked = AsyncMock(side_effect=model)
        monkeypatch.setattr(draft_turn, "draft_document", mocked)
        await b.turn(prompt)
        if meta.get("document_format") == "pdf":
            assert not b.replies
            [(caption, rendered)] = b.uploads
            assert caption == meta["mock_reply"]
            pdf = PdfReader(BytesIO(rendered))
            assert len(pdf.pages) == 1 and fact in pdf.pages[0].extract_text()
        else:
            assert not b.uploads
            assert len(b.replies) == 1 and b.replies[0].startswith(meta["mock_reply"])
        assert mocked.await_count == bool(fact)

        if meta.get("follow_up"):
            await b.turn(prompt)  # duplicate Telegram update
            assert b.replies == [meta["mock_reply"]]
            await b.turn(meta["follow_up"], number=2)
            assert b.replies == [meta["mock_reply"], fact]
            assert not b.uploads

    asyncio.run(run())


def test_text_draft_and_revision_deliver_to_source_topic(boundary, monkeypatch):
    transport = telegram.HearthTelegramChannel(
        telegram.TelegramConfig(reply_to_message=True), telegram.MessageBus(), boundary.settings,
    )
    bot = NS(send_message=AsyncMock())
    monkeypatch.setattr(transport, "_app", NS(bot=bot))
    transport._app_ready.set()
    monkeypatch.setattr(transport, "_remove_reaction", AsyncMock())
    (boundary.allowed / "sample.md").write_text("The east gate opens at eight.")
    model = AsyncMock(side_effect=[
        draft.SourceDraftDecision(action="create", document=draft.SourceDocumentArgs(
            title="Trail", format="text", content_markdown="The east gate opens at eight. See you there.",
        )),
        draft.SourceDraftDecision(action="revise", document=draft.SourceDocumentArgs(
            title="Trail", format="text", content_markdown="The east gate opens at eight.",
        )),
    ])
    monkeypatch.setattr(draft_turn, "draft_document", model)

    async def run():
        for number, prompt in enumerate([
            "Write a message using the local file sample.md", "Make it shorter",
        ], start=1):
            await boundary.turn(prompt, number, thread_id=17, transport=transport)

    asyncio.run(run())
    first, second = [call.kwargs for call in bot.send_message.await_args_list]
    assert [(call["chat_id"], call["message_thread_id"], call["reply_parameters"].message_id)
            for call in (first, second)] == [(42, 17, 1), (42, 17, 2)]
    assert [call["text"] for call in (first, second)] == [
        "The east gate opens at eight. See you there.", "The east gate opens at eight.",
    ]


@pytest.mark.parametrize("flag", ["HEARTH_NB_DOCUMENT_QA_ENABLED", "HEARTH_NB_FILE_READ"])
def test_local_source_requires_both_file_read_flags(flag, boundary, monkeypatch):
    (boundary.allowed / "sample.md").write_text("Synthetic content.")
    monkeypatch.setenv(flag, "0")
    locate = Mock(side_effect=AssertionError("disabled file lookup"))
    model = AsyncMock()
    monkeypatch.setattr(file_read_turn, "_locate", locate)
    monkeypatch.setattr(draft_turn, "draft_document", model)
    asyncio.run(boundary.turn("Write a message using the local file sample.md"))
    assert boundary.replies == ['I couldn\'t find "sample.md".']
    locate.assert_not_called()
    model.assert_not_awaited()


@pytest.mark.parametrize("kind", ["Hearth", "Apple"])
def test_body_mentions_do_not_match_missing_title(kind, boundary, monkeypatch):
    body = "Garden\nThe House is across the road."
    if kind == "Hearth":
        save_note(notebook_backend_from_env(boundary.settings.data_dir), body=body,
                  source_message_id=1, source_chat_id="42")
    else:
        apple_notes.set_apple_notes_fixture_for_tests([{"title": "Garden", "body": body}])
    model = AsyncMock()
    monkeypatch.setattr(draft_turn, "draft_document", model)
    asyncio.run(boundary.turn(f"Write a message using the {kind} note House"))
    assert boundary.replies == ['I couldn\'t find "House".']
    model.assert_not_awaited()


def test_edited_hearth_note_keeps_its_heading(boundary, monkeypatch):
    store = notebook_backend_from_env(boundary.settings.data_dir)
    note, status = save_note(store, body="Garden: A prior fixture.",
                             source_message_id=1, source_chat_id="42")
    assert status == "created"
    updated, status = update_note_body(store, note.id, "House plans\nThe east gate opens at eight.")
    assert status == "updated"
    assert updated.body_norm == "House plans The east gate opens at eight."
    model = AsyncMock(return_value=draft.SourceDraftDecision(
        action="create", document=draft.SourceDocumentArgs(
            title="House plans", format="text", content_markdown="The east gate opens at eight.",
        ),
    ))
    monkeypatch.setattr(draft_turn, "draft_document", model)
    asyncio.run(boundary.turn("Write a message using the Hearth note House plans"))
    assert model.await_args.args[1]["quoted_source"] == "House plans\nThe east gate opens at eight."
    assert boundary.replies == ["The east gate opens at eight."]


@pytest.mark.parametrize("folder", ['Trips', 'Trips "2026" (East) / Winter'])
@pytest.mark.parametrize("bullet", ["", "- "])
def test_same_title_apple_notes_in_same_folder_have_selectable_choices(boundary, monkeypatch, folder, bullet):
    apple_notes.set_apple_notes_fixture_for_tests([
        {"id": "x-coredata://fixture/1", "title": "Trail", "folder": folder,
         "modified_date": "2026-12-08T12:00:00+00:00", "body": "Use the west gate."},
        {"id": "x-coredata://fixture/2", "title": "Trail", "folder": folder,
         "modified_date": "2026-12-09T12:00:00+00:00", "body": "Use the east gate."},
    ])
    async def model_for_source(settings, request):
        return draft.SourceDraftDecision(action="create", document=draft.SourceDocumentArgs(
            title="Trail", format="text", content_markdown=request["quoted_source"],
        ))

    model = AsyncMock(side_effect=model_for_source)
    monkeypatch.setattr(draft_turn, "draft_document", model)

    async def run():
        await boundary.turn(f'Write a message using the Apple note "Trail" in {json.dumps(folder)}')
        heading, _, first, second = boundary.replies[0].splitlines()
        assert "Which one" in heading
        assert f'Apple note "Trail" in {json.dumps(folder)} (2026-12-08' in first
        assert f'Apple note "Trail" in {json.dumps(folder)} (2026-12-09' in second
        model.assert_not_awaited()
        await boundary.turn(bullet + first.removeprefix("- "), number=2)
        await boundary.turn(bullet + second.removeprefix("- "), number=3)
        assert boundary.replies[1:] == ["Use the west gate.", "Use the east gate."]

    asyncio.run(run())


def test_upload_drafting_retains_only_redacted_text_in_memory(boundary):
    store = document_memory_store(boundary.settings.data_dir)
    synthetic_credential = "synthetic-credential-fixture"
    register_exact_secret(synthetic_credential)
    store.upsert_thread_document(
        "42", file_key="spreadsheet", filename="sample.csv", kind="csv",
        segments=[f"The exhibit opens at noon. {synthetic_credential}"],
        chars_total=50, pages_total=1,
        table_payload={"headers": ["column"], "rows": [["table-only fixture"]]},
    )
    asyncio.run(boundary.ingest("42", "newer", "different.md", "Current upload."))
    [(_, text)] = store.find_draft_uploads("42", "SAMPLE.csv")
    assert text == "The exhibit opens at noon. <REDACTED>"
    assert store.find_draft_uploads("99", "sample.csv") == []
    with closing(sqlite3.connect(store.path)) as db, closing(sqlite3.connect(":memory:")) as backup:
        db.backup(backup)
        dump = "\n".join(backup.iterdump())
    assert "draft_uploads" not in dump
    assert all(value not in dump for value in (
        "The exhibit opens at noon.", "table-only fixture", synthetic_credential,
    ))


def test_existing_legacy_draft_upload_table_is_removed(boundary):
    store = document_memory_store(boundary.settings.data_dir)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("CREATE TABLE draft_uploads (body_json TEXT)")
        db.execute("INSERT INTO draft_uploads VALUES ('obsolete synthetic data')")
    fresh_store = document_memory.HearthDbStore(store.path)
    assert fresh_store.find_draft_uploads("42", "sample.md") == []
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name = 'draft_uploads'").fetchone() is None


def test_upload_history_is_capped_and_expires(boundary, monkeypatch):
    monkeypatch.setattr(document_memory, "monotonic", lambda: 0)

    async def run():
        for n in range(21):
            await boundary.ingest("42", str(n), f"sample{n}.md", "Synthetic content.")

    asyncio.run(run())
    store = document_memory_store(boundary.settings.data_dir)
    assert store.find_draft_uploads("42", "sample0.md") == []
    assert store.find_draft_uploads("42", "sample1.md")[0][1] == "Synthetic content."
    assert store.find_draft_uploads("42", "sample20.md")[0][1] == "Synthetic content."
    monkeypatch.setattr(document_memory, "monotonic", lambda: 3600)
    assert store.find_draft_uploads("42", "sample20.md") == []


@pytest.mark.parametrize("disabled_operation", ["ingest", "lookup", "ordinary_draft"])
def test_disabling_flag_purges_upload_history(boundary, monkeypatch, disabled_operation):
    store = document_memory_store(boundary.settings.data_dir)
    asyncio.run(boundary.ingest("42", "first", "first.md", "First fixture."))
    assert store.find_draft_uploads("42", "first.md")[0][1] == "First fixture."
    monkeypatch.setenv(draft.SOURCE_DRAFT_FLAG, "0")
    if disabled_operation == "ingest":
        asyncio.run(boundary.ingest("42", "second", "second.md", "Second fixture."))
    elif disabled_operation == "lookup":
        assert store.find_draft_uploads("42", "first.md") == []
    else:
        model = AsyncMock(return_value=draft.DraftDecision(action="create", document=draft.DocumentArgs(
            title="Ordinary", format="md", content_markdown="Independent draft.",
        )))
        monkeypatch.setattr(draft_turn, "draft_document", model)
        asyncio.run(boundary.turn("Write a Markdown report"))
        model.assert_awaited_once()
    monkeypatch.setenv(draft.SOURCE_DRAFT_FLAG, "1")
    assert store.find_draft_uploads("42", "first.md") == []
    assert store.find_draft_uploads("42", "second.md") == []


def test_flag_off_does_not_offer_text_schema_or_saved_text_prompt(boundary, monkeypatch):
    (boundary.allowed / "sample.md").write_text("The east gate opens at eight.")
    created = draft.SourceDraftDecision(action="create", document=draft.SourceDocumentArgs(
        title="Trail", format="text", content_markdown="Use the east gate.",
    ))
    with monkeypatch.context() as patch:
        patch.setattr(draft_turn, "draft_document", AsyncMock(return_value=created))
        asyncio.run(boundary.turn("Write a message using the local file sample.md"))
    assert boundary.replies == ["Use the east gate."]

    monkeypatch.setenv(draft.SOURCE_DRAFT_FLAG, "0")
    response = json.dumps({"message": {"content": '{"action":"none","document":null}'}}).encode()
    connection = Mock()
    connection.getresponse.return_value = NS(status=200, read=lambda _: response)
    monkeypatch.setattr(draft.http.client, "HTTPConnection", Mock(return_value=connection))
    reply = asyncio.run(draft_turn.deliver_draft(
        load_settings(), NS(), InboundMessage(
            channel="telegram", sender_id="42", chat_id="42",
            content="Write a report", metadata={"message_id": 2},
        ), "42", NS(finalized=False),
    ))
    assert reply is None
    payload = json.loads(connection.request.call_args.args[2])
    assert payload["format"]["$defs"]["DocumentArgs"]["properties"]["format"]["enum"] == [
        "docx", "md", "pdf",
    ]
    assert payload["messages"][0]["content"] == draft._PROMPT
    assert json.loads(payload["messages"][1]["content"])["last_document"] is None
    assert draft._system_prompt({"last_document": created.document.model_dump()}) == draft._PROMPT


@pytest.mark.parametrize("fmt", ["md", "docx", "pdf"])
def test_flag_off_revises_earlier_file_despite_newer_text_draft(boundary, monkeypatch, fmt):
    (boundary.allowed / "sample.md").write_text("Grounded text fixture.")
    ordinary = draft.DocumentArgs(title="Ordinary", format=fmt, content_markdown="Earlier file fixture.")
    grounded = draft.SourceDocumentArgs(title="Grounded", format="text", content_markdown="Grounded text fixture.")
    with monkeypatch.context() as patch:
        patch.setattr(draft_turn, "draft_document", AsyncMock(side_effect=[
            draft.DraftDecision(action="create", document=ordinary),
            draft.SourceDraftDecision(action="create", document=grounded),
        ]))
        asyncio.run(boundary.turn("Write a report", thread_id=17))
        asyncio.run(boundary.turn("Write a message using the local file sample.md", 2, thread_id=17))
    assert boundary.replies == [grounded.content_markdown]

    monkeypatch.setenv(draft.SOURCE_DRAFT_FLAG, "0")
    revised = draft.DraftDecision(action="revise", document=ordinary.model_copy(
        update={"content_markdown": "Shorter file fixture."},
    ))
    response = json.dumps({"message": {"content": revised.model_dump_json()}}).encode()
    connection = Mock()
    connection.getresponse.return_value = NS(status=200, read=lambda _: response)
    monkeypatch.setattr(draft.http.client, "HTTPConnection", Mock(return_value=connection))
    asyncio.run(boundary.turn("Make it shorter", 3, thread_id=17))
    payload = json.loads(connection.request.call_args.args[2])
    assert payload["format"] == draft.DraftDecision.model_json_schema()
    assert payload["messages"][0]["content"] == draft._PROMPT
    assert json.loads(payload["messages"][1]["content"])["last_document"] == ordinary.model_dump()
    assert [caption for caption, _ in boundary.uploads] == [
        f"Created Ordinary-v1.{fmt}.", f"Created Ordinary-v2.{fmt}.",
    ]
    assert boundary.uploads[0][1] != boundary.uploads[1][1]


def test_duplicate_upload_choices_can_be_pasted_with_original_format(
    boundary, monkeypatch,
):
    prompt = "Write a report using the sent document sample.md as Markdown"
    bullet = "- "

    async def model_for_source(settings, request):
        assert request["named_source_format"] == "md"
        return draft.DraftDecision(action="create", document=draft.DocumentArgs(
            title="Report", format="md", content_markdown=request["quoted_source"],
        ))

    model = AsyncMock(side_effect=model_for_source)
    monkeypatch.setattr(draft_turn, "draft_document", model)

    async def run():
        await boundary.ingest("42", "first", "sample.md", "First exhibit fixture.")
        await boundary.ingest("42", "second", "sample.md", "Second exhibit fixture.")
        await boundary.turn(prompt)
        heading, _, first, second = boundary.replies[0].splitlines()
        assert "Which one" in heading
        assert first != second and all('sample.md' in line for line in (first, second))
        model.assert_not_awaited()
        await boundary.turn(bullet + first.removeprefix("- "), 2)
        await boundary.turn(bullet + second.removeprefix("- "), 3)

    asyncio.run(run())
    assert len(boundary.replies) == 1
    first, second = boundary.uploads
    assert first[0] == second[0] == "Created Report-v1.md."
    assert b"First exhibit fixture." in first[1] and b"Second exhibit fixture." in second[1]


@pytest.mark.parametrize("bullet", ["- ", "• "])
def test_unrelated_bullet_is_not_a_source_selection(boundary, bullet):
    assert named_source_request(bullet + "Pack a bag using the checklist") is None


@pytest.mark.parametrize("case", _CHOICE_CASES, ids=lambda case: case["name"])
def test_hea466_copied_ambiguity_choice(case, boundary, monkeypatch):
    meta = case["metadata"]
    fixture = meta["fixture"]
    name = fixture["name"]
    first_body, second_body = fixture["bodies"]
    paths = {}
    source_names = []
    store = notebook_backend_from_env(boundary.settings.data_dir)
    for number, body in enumerate(fixture["bodies"], start=1):
        if fixture["kind"] == "note":
            note, status = save_note(
                store, body=f"{name}\n{body}", source_message_id=number, source_chat_id="42",
            )
            assert status == "created"
            source_names.append(str(note.id))
        else:
            folder = boundary.allowed / str(number)
            folder.mkdir()
            path = folder / name
            path.write_text(body)
            paths[path] = body
            source_names.append(str(path.resolve()))

    expected = meta["expected"]
    model = AsyncMock(return_value=draft.SourceDraftDecision(
        action="create", document=draft.SourceDocumentArgs(
            title="Summary", format="text", content_markdown=second_body,
        ),
    ))
    monkeypatch.setattr(draft_turn, "draft_document", model)

    async def run():
        prompt = case["inputs"]["prompt"]
        parsed = named_source_request(prompt)
        assert parsed.name.casefold() == name.casefold()
        assert (parsed.request, parsed.style, parsed.format) == (
            expected["request"], expected["style"], expected["format"],
        )

        await boundary.turn(prompt)
        [reply] = boundary.replies
        heading, _, *choices = reply.splitlines()
        assert "Which one" in heading
        selections = {
            named_source_request(line).name: line.removeprefix("- ") for line in choices
        }
        assert set(selections) == set(source_names)
        model.assert_not_awaited()

        selection = selections[source_names[1]]
        plain = named_source_request(selection)
        assert (plain.request, plain.style, plain.format) == (parsed.request, parsed.style, parsed.format)
        for number, prefix in enumerate(("", "• ", "•\N{NO-BREAK SPACE}"), start=2):
            copied = prefix + selection
            assert named_source_request(copied) == plain
            await boundary.turn(copied, number=number)
            request = model.await_args.args[1]
            assert request["named_source_format"] == expected["format"]
            assert second_body in request["quoted_source"] and first_body not in request["quoted_source"]
            if expected["style"]:
                assert expected["style"] in request["request"]
            assert boundary.replies[-1] == second_body

        assert model.await_count == 3
        assert not boundary.uploads
        assert all(path.read_text() == body for path, body in paths.items())

    asyncio.run(run())


@pytest.mark.parametrize("target", [
    "a summary as PDF using a friendly tone",
    "a summary using a friendly tone as PDF",
    "a summary using a friendly tone (PDF)",
    "a guide to Italy using a friendly tone as PDF",
])
def test_hea466_explicit_output_format_with_style(boundary, target):
    parsed = named_source_request(f"Turn my trip notes into {target}")
    assert parsed.name == "trip"
    assert parsed.format == "pdf"
    assert parsed.style == "using a friendly tone"


@pytest.mark.parametrize(("ending", "request_ending", "style", "output_format"), [
    ("", "", "", "text"),
    (" using a friendly tone", "", "using a friendly tone", "text"),
    (" as PDF using a friendly tone", " as PDF", "using a friendly tone", "pdf"),
    (" using a friendly tone as PDF", " PDF", "using a friendly tone", "pdf"),
])
def test_hea466_target_containing_using(boundary, ending, request_ending, style, output_format):
    target = "a guide to using the booking portal"
    parsed = named_source_request(f"Turn my trip notes into {target}{ending}")
    assert parsed.name == "trip"
    assert (parsed.request, parsed.style, parsed.format) == (
        f"Draft {target}{request_ending}", style, output_format,
    )


@pytest.mark.parametrize("topic", ["to safely", "for carefully", "on very safely", "about much more safely"])
@pytest.mark.parametrize("style", ["", "using a friendly tone"])
def test_hea466_target_containing_adverbs_before_using(boundary, topic, style):
    target = f"a guide {topic} using the booking portal"
    prompt = f"Turn my trip notes into {target} as PDF"
    parsed = named_source_request(f"{prompt} {style}" if style else prompt)
    assert parsed.name == "trip"
    assert (parsed.request, parsed.style, parsed.format) == (f"Draft {target} as PDF", style, "pdf")


@pytest.mark.parametrize("prefix", ["", "• ", "•\N{NO-BREAK SPACE}"])
def test_hea466_bare_filename_is_not_a_source_selection(boundary, prefix):
    assert named_source_request(prefix + "budget.md") is None


def test_local_draft_rejects_partial_filename(boundary, monkeypatch):
    longer = boundary.allowed / "Budget 2027.md"
    longer.write_text("Synthetic budget fixture.")
    model = AsyncMock()
    monkeypatch.setattr(draft_turn, "draft_document", model)
    asyncio.run(boundary.turn("Draft a message using the local file Budget"))
    assert boundary.replies == ["I couldn't find a file called Budget in the folders you allowed."]
    model.assert_not_awaited()
    monkeypatch.setenv(draft.SOURCE_DRAFT_FLAG, "0")
    assert file_read_turn._locate("Budget", True)[0] == longer.resolve()


def test_process_wide_upload_cap_includes_multiple_stores(boundary, monkeypatch, tmp_path):
    monkeypatch.setattr(document_memory, "_DRAFT_UPLOAD_MAX", 2)
    first_store = document_memory_store(boundary.settings.data_dir)
    other_store = document_memory_store(tmp_path / "second-store")
    for store, chat in ((first_store, "42"), (other_store, "42"), (first_store, "99")):
        store.upsert_thread_document(chat, file_key="one", filename="sample.md", kind="text",
                                     segments=["Upload fixture."], chars_total=15, pages_total=1)
    assert first_store.find_draft_uploads("42", "sample.md") == []
    assert other_store.find_draft_uploads("42", "sample.md")
    assert first_store.find_draft_uploads("99", "sample.md")


def test_upload_expires_without_any_later_upload_or_lookup(boundary, monkeypatch):
    monkeypatch.setattr(document_memory, "_DRAFT_UPLOAD_TTL_S", 0.5)
    asyncio.run(boundary.ingest("42", "first", "sample.md", "Upload fixture."))
    timer = document_memory._UPLOAD_TIMER
    assert timer is not None
    timer.join(timeout=3)
    with document_memory._UPLOAD_LOCK:
        assert not document_memory._UPLOADS
        assert document_memory._UPLOAD_TIMER is None


def test_local_source_copy_stays_in_hearth_documents(boundary, tmp_path, monkeypatch):
    path = boundary.allowed / "sample.md"
    path.write_text("The west exhibit opens at noon.")
    root = tmp_path / "Hearth" / "Documents"
    copy = Mock(wraps=file_read_turn._copy_local_file)
    monkeypatch.setattr(file_read_turn, "_copy_local_file", copy)
    model = AsyncMock(return_value=draft.SourceDraftDecision(action="create", document=draft.SourceDocumentArgs(
        title="Exhibit", format="text", content_markdown=path.read_text(),
    )))
    monkeypatch.setattr(draft_turn, "draft_document", model)
    asyncio.run(boundary.turn("Write a message using the local file sample.md"))
    copy.assert_called_once()
    original, temporary, *_ = copy.call_args.args
    assert original == path.resolve()
    assert temporary.resolve().is_relative_to(root.resolve())
    assert not temporary.exists()
    assert model.await_args.args[1]["quoted_source"] == path.read_text() == "The west exhibit opens at noon."


@pytest.mark.parametrize("scenario", ["duplicate-file", "duplicate-upload", "outside-symlink", "other-chat"])
def test_source_failures_stop_before_drafting(scenario, boundary, tmp_path, monkeypatch):
    b = boundary
    fake_model = AsyncMock(side_effect=AssertionError("source must be resolved first"))
    monkeypatch.setattr(draft_turn, "draft_document", fake_model)

    async def run():
        prompt = "Write a message using the local file sample.md"
        if scenario == "duplicate-file":
            for folder in (b.allowed / "a", b.allowed / "b"):
                folder.mkdir()
                (folder / "sample.md").write_text("Synthetic content.")
        elif scenario == "duplicate-upload":
            await b.ingest("42", "one", "sample.md", "One fixture.")
            await b.ingest("42", "two", "sample.md", "Another fixture.")
            prompt = "Write a message using the sent document sample.md"
        elif scenario == "outside-symlink":
            outside = tmp_path / "outside.md"
            outside.write_text("Outside fixture.")
            (b.allowed / "sample.md").symlink_to(outside)
            prompt = f'Write a message using the local file "{b.allowed / "sample.md"}"'
        else:
            await b.ingest("99", "one", "sample.md", "Other chat fixture.")
            prompt = "Write a message using the sent document sample.md"

        await b.turn(prompt)
        [reply] = b.replies
        if scenario in {"duplicate-file", "duplicate-upload"}:
            assert "Which" in reply
        elif scenario == "outside-symlink":
            assert reply == file_read_turn.OUTSIDE
        else:
            assert reply.startswith("I couldn't find")
        fake_model.assert_not_awaited()
        assert not b.uploads

    asyncio.run(run())
