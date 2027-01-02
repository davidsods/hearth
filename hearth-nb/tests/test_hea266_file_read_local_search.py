"""HEA-266: HEA-52 follow-ups for the local file-read path (synthetic files only)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from hearth_nb import file_read_turn
from hearth_nb.app import load_settings
from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.ingest import ingest_inbound_document
from hearth_nb.documents.types import InboundDocument
from hearth_nb.settings import reload_settings
from hearth_nb.tools.file_search import SearchLocalFilesTool
from hearth_nb_dev.eval.file_search_env import enable_eval_file_search


@pytest.fixture
def folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, save_connected_folder) -> Path:
    allowed = tmp_path / "seed"
    allowed.mkdir()
    (allowed / "AFTER-EVERY-TASK.md").write_text("Every task ends with a NEAR-MATCH-MARKER note.")
    (allowed / "trip.txt").write_text("Local trip file: LOCAL-TRIP-MARKER-266.")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "1")
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_FILE_SEARCH_ROOTS", str(allowed))
    save_connected_folder(allowed)
    monkeypatch.setattr(file_read_turn, "_spotlight", lambda term, root: [])
    return allowed


def _turn(prompt: str, chat_id: str = "c"):
    settings = load_settings()
    return asyncio.run(file_read_turn.try_file_read_turn(prompt, settings=settings, chat_id=chat_id))


def _upload(
    chat_id: str, name: str, text: str, tmp_path: Path, mime_type: str | None = None
) -> None:
    """Put an uploaded attachment called ``name`` in the thread, as a Telegram upload would."""
    settings = load_settings()
    upload = tmp_path / "upload" / name
    upload.parent.mkdir(exist_ok=True)
    upload.write_text(text)
    outcome = asyncio.run(
        ingest_inbound_document(
            settings,
            document_memory_store(settings.data_dir),
            chat_id,
            "",
            InboundDocument(filename=name, file_key="upload-266", path=upload, mime_type=mime_type),
        )
    )
    assert outcome.ok
    stored = document_memory_store(settings.data_dir).get_thread_document(chat_id)
    assert stored is not None and stored.filename == name


def _stored_key(chat_id: str = "c") -> str:
    stored = document_memory_store(load_settings().data_dir).get_thread_document(chat_id)
    assert stored is not None
    return stored.file_key


# 1. Explicit local-file ask beats an uploaded attachment with the same name.


def test_local_file_ask_beats_same_named_attachment(folders: Path, tmp_path: Path) -> None:
    _upload("c", "trip.txt", "Uploaded attachment: UPLOAD-TRIP-MARKER-266.", tmp_path)
    turn = _turn("Read my local file named trip.txt")
    assert turn is not None and turn.searched and turn.view is not None
    assert "LOCAL-TRIP-MARKER-266" in turn.view.excerpt
    assert "UPLOAD-TRIP-MARKER-266" not in turn.view.excerpt
    assert _stored_key().startswith("localfile-")


def test_plain_name_still_keeps_same_named_attachment(folders: Path, tmp_path: Path) -> None:
    _upload("c", "trip.txt", "Uploaded attachment: UPLOAD-TRIP-MARKER-266.", tmp_path)
    assert _turn("summarize trip.txt") is None
    assert _stored_key() == "upload-266"


def test_local_file_ask_missing_locally_does_not_fall_back_to_attachment(
    folders: Path, tmp_path: Path
) -> None:
    _upload("c", "notes-266.txt", "Uploaded attachment: UPLOAD-NOTES-MARKER-266.", tmp_path)
    turn = _turn("Open my local file named notes-266.txt")
    assert turn is not None and turn.view is None
    assert "couldn't find a file called notes-266.txt" in turn.reply
    assert _stored_key() == "upload-266"


# 2. A complete filename that does not exist is a miss, not a word-based near match.


@pytest.mark.parametrize(
    "prompt",
    [
        "Open my local file named after-task.md",
        "read after-task.md",
        "Find my local file named after-task.md, open it and summarize what it says.",
    ],
)
def test_missing_complete_filename_is_a_miss(prompt: str, folders: Path) -> None:
    turn = _turn(prompt)
    assert turn is not None and turn.view is None
    assert "couldn't find a file called after-task.md" in turn.reply
    assert document_memory_store(load_settings().data_dir).get_thread_document("c") is None


def test_exact_complete_filename_still_opens(folders: Path) -> None:
    turn = _turn("read after-every-task.md")
    assert turn is not None and turn.view is not None
    assert "NEAR-MATCH-MARKER" in turn.view.excerpt


def test_complete_filename_does_not_match_double_extension_stem(folders: Path) -> None:
    (folders / "after-task.md.txt").write_text("Double extension: STEM-MATCH-MARKER.")
    turn = _turn("Open my local file named after-task.md")
    assert turn is not None and turn.view is None
    assert "couldn't find a file called after-task.md" in turn.reply


def test_complete_filename_prefers_exact_over_double_extension(folders: Path) -> None:
    (folders / "trip.txt.bak").write_text("Backup copy: BACKUP-MARKER.")
    turn = _turn("read trip.txt")
    assert turn is not None and turn.view is not None
    assert "LOCAL-TRIP-MARKER-266" in turn.view.excerpt


def test_dotted_title_keeps_word_match(folders: Path) -> None:
    (folders / "Q1-2026-budget.md").write_text("Budget notes: DOTTED-TITLE-MARKER.")
    turn = _turn("find my local file named Q1.2026 budget")
    assert turn is not None
    assert (turn.view is not None and "DOTTED-TITLE-MARKER" in turn.view.excerpt) or (
        "Q1-2026-budget.md" in (turn.reply or "")
    )


def test_about_local_files_question_keeps_attachment(
    folders: Path, tmp_path: Path
) -> None:
    _upload("c", "trip.txt", "Uploaded attachment: UPLOAD-TRIP-MARKER-266.", tmp_path)
    assert _turn("What does trip.txt say about local files?") is None
    assert _stored_key() == "upload-266"


def test_unsupported_extension_filename_is_not_a_near_match(folders: Path) -> None:
    (folders / "report-rtf.md").write_text("Near match: RTF-NEAR-MARKER.")
    turn = _turn("Open my local file named report.rtf")
    assert turn is not None and turn.view is None
    assert "couldn't find a file called report.rtf" in turn.reply


def test_name_without_extension_keeps_word_match(folders: Path) -> None:
    turn = _turn("find my local file named every task")
    assert turn is not None
    assert turn.view is not None or "AFTER-EVERY-TASK.md" in (turn.reply or "")


# 3. Default eval lane turns on file read, scoped to the synthetic eval fixture folder.


def _runtime(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(config=SimpleNamespace(work_dir=tmp_path / "work"))


def test_eval_lane_defaults_file_read_on_fixture_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in (
        "HEARTH_NB_FILE_READ",
        "HEARTH_NB_DOCUMENT_QA_ENABLED",
        "HEARTH_FILE_SEARCH_ROOTS",
        "HEARTH_NB_FILE_SEARCH_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    with enable_eval_file_search(_runtime(tmp_path)):  # type: ignore[arg-type]
        fixture = tmp_path / "work" / "local-search-fixtures"
        assert os.environ["HEARTH_NB_FILE_READ"] == "1"
        assert os.environ["HEARTH_NB_DOCUMENT_QA_ENABLED"] == "1"  # file read needs document QA
        assert os.environ["HEARTH_FILE_SEARCH_ROOTS"] == str(fixture)
        assert fixture.is_dir()
    assert "HEARTH_NB_FILE_READ" not in os.environ
    assert "HEARTH_NB_DOCUMENT_QA_ENABLED" not in os.environ
    assert "HEARTH_FILE_SEARCH_ROOTS" not in os.environ


def test_eval_lane_keeps_document_qa_explicitly_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_NB_FILE_READ", raising=False)
    monkeypatch.delenv("HEARTH_FILE_SEARCH_ROOTS", raising=False)
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "0")
    with enable_eval_file_search(_runtime(tmp_path)):  # type: ignore[arg-type]
        assert os.environ["HEARTH_NB_FILE_READ"] == "1"
        assert os.environ["HEARTH_NB_DOCUMENT_QA_ENABLED"] == "0"
    assert os.environ["HEARTH_NB_DOCUMENT_QA_ENABLED"] == "0"


def test_eval_lane_turns_document_qa_on_when_file_read_explicitly_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_FILE_SEARCH_ROOTS", raising=False)
    monkeypatch.delenv("HEARTH_NB_DOCUMENT_QA_ENABLED", raising=False)
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "1")
    with enable_eval_file_search(_runtime(tmp_path)):  # type: ignore[arg-type]
        assert os.environ["HEARTH_NB_DOCUMENT_QA_ENABLED"] == "1"
    assert "HEARTH_NB_DOCUMENT_QA_ENABLED" not in os.environ
    assert os.environ["HEARTH_NB_FILE_READ"] == "1"


@pytest.mark.parametrize("blank", ["", "  "])
def test_eval_lane_treats_blank_file_read_as_unset(
    blank: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_FILE_SEARCH_ROOTS", raising=False)
    monkeypatch.setenv("HEARTH_NB_FILE_READ", blank)
    with enable_eval_file_search(_runtime(tmp_path)):  # type: ignore[arg-type]
        assert os.environ["HEARTH_NB_FILE_READ"] == "1"
    assert os.environ["HEARTH_NB_FILE_READ"] == blank


def test_eval_lane_stages_local_files_in_work_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_FILE_SEARCH_ROOTS", raising=False)
    monkeypatch.delenv("HEARTH_NB_FILE_READ", raising=False)
    monkeypatch.delenv("HEARTH_NB_FILE_SEARCH_ENABLED", raising=False)
    monkeypatch.delenv("HEARTH_DATA_DIR", raising=False)
    saved = tmp_path / "work" / "connection-scopes.json"
    with monkeypatch.context() as env:
        env.setenv("HOME", str(tmp_path))
        with enable_eval_file_search(_runtime(tmp_path)):  # type: ignore[arg-type]
            assert os.environ["HEARTH_DATA_DIR"] == str((tmp_path / "work").resolve())
            reload_settings()
            found = asyncio.run(SearchLocalFilesTool().execute(query="README-eval-fixture"))
            assert saved.is_file()
        reload_settings()
    assert "README-eval-fixture.md" in found
    assert not saved.exists()
    assert "HEARTH_DATA_DIR" not in os.environ


def test_eval_lane_keeps_caller_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller_data = tmp_path / "caller-data"
    monkeypatch.delenv("HEARTH_FILE_SEARCH_ROOTS", raising=False)
    monkeypatch.delenv("HEARTH_NB_FILE_READ", raising=False)
    monkeypatch.setenv("HEARTH_DATA_DIR", str(caller_data))
    with enable_eval_file_search(_runtime(tmp_path)):  # type: ignore[arg-type]
        assert os.environ["HEARTH_DATA_DIR"] == str(caller_data)
    assert os.environ["HEARTH_DATA_DIR"] == str(caller_data)


@pytest.mark.parametrize("value", ["0", "1"])
def test_eval_lane_keeps_explicit_file_read_setting(
    value: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_FILE_SEARCH_ROOTS", raising=False)
    monkeypatch.setenv("HEARTH_NB_FILE_READ", value)
    with enable_eval_file_search(_runtime(tmp_path)):  # type: ignore[arg-type]
        assert os.environ["HEARTH_NB_FILE_READ"] == value
    assert os.environ["HEARTH_NB_FILE_READ"] == value


def test_eval_lane_leaves_file_read_off_for_caller_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller_roots = tmp_path / "caller-roots"
    caller_roots.mkdir()
    monkeypatch.delenv("HEARTH_NB_FILE_READ", raising=False)
    monkeypatch.delenv("HEARTH_NB_DOCUMENT_QA_ENABLED", raising=False)
    monkeypatch.setenv("HEARTH_FILE_SEARCH_ROOTS", str(caller_roots))
    with enable_eval_file_search(_runtime(tmp_path)):  # type: ignore[arg-type]
        assert "HEARTH_NB_FILE_READ" not in os.environ
        assert "HEARTH_NB_DOCUMENT_QA_ENABLED" not in os.environ
        assert os.environ["HEARTH_FILE_SEARCH_ROOTS"] == str(caller_roots)
    assert "HEARTH_NB_FILE_READ" not in os.environ


# 4. Final fix round: spaces / long extensions, capped walk, "local file about" asks.


@pytest.mark.parametrize(
    ("missing", "near"),
    [
        ("quarterly report.rtf", "quarterly-report-rtf.md"),
        ("report.webarchive", "report-webarchive.md"),
        ("trip notes.pages", "trip-notes-pages.txt"),
    ],
)
def test_spaced_or_long_extension_filename_is_not_a_near_match(
    missing: str, near: str, folders: Path
) -> None:
    (folders / near).write_text("Near match: SPACED-NEAR-MARKER.")
    turn = _turn(f"Open my local file named {missing}")
    assert turn is not None and turn.view is None
    assert f"couldn't find a file called {missing}" in turn.reply


def test_spaced_filename_exact_match_still_opens(folders: Path) -> None:
    (folders / "quarterly report.rtf").write_text("Exact: SPACED-EXACT-MARKER.")
    (folders / "quarterly-report-rtf.md").write_text("Near match: SPACED-NEAR-MARKER.")
    turn = _turn("Open my local file named quarterly report.rtf")
    assert turn is not None
    assert "SPACED-NEAR-MARKER" not in ((turn.view.excerpt if turn.view else "") + (turn.reply or ""))
    # .rtf is found by its exact name; it is not a readable format, so it is not opened.
    assert turn.reply == "I couldn't read that."
    assert document_memory_store(load_settings().data_dir).get_thread_document("c") is None


def _fill_with_budget_hits(folders: Path, count: int = 130) -> None:
    for i in range(count):
        (folders / f"budget-note-{i:03d}.md").write_text(f"Budget note {i} mentions budget.")


def test_exact_complete_filename_survives_full_walk_cap(folders: Path) -> None:
    _fill_with_budget_hits(folders)
    (folders / "zz-exact").mkdir()
    (folders / "zz-exact" / "budget.md").write_text("Exact budget: CAPPED-EXACT-MARKER.")
    assert file_read_turn._find("budget.md", [folders.resolve()]) == [
        (folders / "zz-exact" / "budget.md").resolve()
    ]


def test_exact_stem_match_survives_full_walk_cap(folders: Path) -> None:
    _fill_with_budget_hits(folders)
    (folders / "zz-exact").mkdir()
    (folders / "zz-exact" / "budget.txt").write_text("Exact budget stem: CAPPED-STEM-MARKER.")
    assert file_read_turn._find("budget", [folders.resolve()]) == [
        (folders / "zz-exact" / "budget.txt").resolve()
    ]


def test_local_file_about_beats_same_named_attachment(folders: Path, tmp_path: Path) -> None:
    (folders / "Budget.md").write_text("Local budget: LOCAL-BUDGET-MARKER-266.")
    _upload(
        "c", "Budget", "Uploaded attachment: UPLOAD-BUDGET-MARKER-266.", tmp_path, "text/plain"
    )
    turn = _turn("Find my local file about Budget")
    assert turn is not None and turn.searched and turn.reply is not None
    assert "I found Budget.md" in turn.reply and "and opened it" in turn.reply
    assert _stored_key().startswith("localfile-")


def test_file_about_without_local_keeps_same_named_attachment(
    folders: Path, tmp_path: Path
) -> None:
    (folders / "Budget.md").write_text("Local budget: LOCAL-BUDGET-MARKER-266.")
    _upload(
        "c", "Budget", "Uploaded attachment: UPLOAD-BUDGET-MARKER-266.", tmp_path, "text/plain"
    )
    assert _turn("Find my file about Budget") is None
    assert _stored_key() == "upload-266"


def test_dotted_quarter_title_keeps_word_match(folders: Path) -> None:
    (folders / "Budget-Q1.md").write_text("Q1 budget: QUARTER-TITLE-MARKER.")
    turn = _turn("find my local file named Budget.Q1")
    assert turn is not None
    assert "couldn't find" not in (turn.reply or "")
    assert (turn.view is not None and "QUARTER-TITLE-MARKER" in turn.view.excerpt) or (
        "Budget-Q1.md" in (turn.reply or "")
    )


def test_dotted_version_title_keeps_word_match(folders: Path) -> None:
    (folders / "Budget-v2.md").write_text("v2 budget: VERSION-TITLE-MARKER.")
    turn = _turn("find my local file named Budget.v2")
    assert turn is not None
    assert "couldn't find" not in (turn.reply or "")
    assert (turn.view is not None and "VERSION-TITLE-MARKER" in turn.view.excerpt) or (
        "Budget-v2.md" in (turn.reply or "")
    )


def test_dotted_version_title_exact_file_wins(folders: Path) -> None:
    (folders / "Budget.v2").write_text("exact version file")
    (folders / "Budget-v2.md").write_text("v2 budget: VERSION-TITLE-MARKER.")
    assert file_read_turn._find("Budget.v2", [folders.resolve()]) == [(folders / "Budget.v2").resolve()]


# HEA-369: conventional document status suffixes can be part of an exact title.


@pytest.mark.parametrize(("requested", "filename"), [
    ("Budget.Final", "Budget.Final.md"),
    ("budget.draft", "Budget.Draft.txt"),
    ("Budget.Revised", "Budget.Revised.md"),
])
def test_file_read_matches_exact_dotted_title(folders: Path, requested: str, filename: str) -> None:
    (folders / filename).write_text("Synthetic status-title marker.")
    (folders / "Budget-Final-Notes.md").write_text("Unrelated budget file.")
    turn = _turn(f"Read my local file named {requested}")
    assert turn is not None and turn.view is not None
    assert "Synthetic status-title marker." in turn.view.excerpt


def test_dotted_title_with_two_exact_stems_is_ambiguous(folders: Path) -> None:
    (folders / "Budget.Final.md").write_text("A.")
    (folders / "Budget.Final.txt").write_text("B.")
    turn = _turn("Open my local file named Budget.Final")
    assert turn is not None and turn.view is None
    assert "more than one match" in turn.reply
    assert "Budget.Final.md" in turn.reply and "Budget.Final.txt" in turn.reply


def test_exact_basename_still_wins_over_dotted_title(folders: Path) -> None:
    exact = folders / "Budget.Final"
    exact.write_text("Exact basename.")
    (folders / "Budget.Final.md").write_text("Same stem.")
    assert file_read_turn._find("Budget.Final", [folders.resolve()]) == [exact.resolve()]


@pytest.mark.parametrize(("request_name", "near"), [
    ("Budget.Final", "Budget-Final.md"),
    ("Budget.Final", "Budget.Final.Notes.md"),
    ("report.webarchive", "report.webarchive.md"),
    ("quarterly report.rtf", "quarterly report.rtf.txt"),
    ("report.customextension", "report.customextension.md"),
])
def test_dotted_title_does_not_weaken_exact_matching(folders: Path, request_name: str, near: str) -> None:
    (folders / near).write_text("Off-target fixture.")
    turn = _turn(f"Open my local file named {request_name}")
    assert turn is not None and turn.view is None
    assert f"couldn't find a file called {request_name}" in turn.reply


# HEA-367: recognize explicit Open... filenames without changing what can be read.


@pytest.mark.parametrize("name", ["quarterly report.rtf", "report.webarchive"])
def test_bare_open_looks_up_an_exact_but_unsupported_filename(folders: Path, name: str) -> None:
    (folders / name).write_text("Synthetic unsupported file.")
    turn = _turn(f"Open {name}")
    assert turn is not None and turn.searched and turn.view is None
    assert turn.reply == "I couldn't read that."


@pytest.mark.parametrize(("name", "other"), [
    ("quarterly report.rtf", "quarterly report.rtf.md"),
    ("report.webarchive", "report-webarchive.md"),
    ("release notes.md", "release additional notes.md"),
])
def test_bare_open_filename_never_selects_a_near_match(folders: Path, name: str, other: str) -> None:
    (folders / other).write_text("Synthetic irrelevant file.")
    turn = _turn(f"Open {name}")
    assert turn is not None and turn.searched and turn.view is None
    assert f"couldn't find a file called {name}" in turn.reply


def test_bare_open_multiword_supported_filename(folders: Path) -> None:
    (folders / "release notes.md").write_text("Synthetic release notes.")
    turn = _turn("Open release notes.md")
    assert turn is not None and turn.searched
    assert "I found release notes.md" in turn.reply and "and opened it" in turn.reply


def test_open_local_file_without_named_still_prefers_local(folders: Path, tmp_path: Path) -> None:
    (folders / "report.md").write_text("Synthetic local report.")
    _upload("c", "report.md", "Synthetic upload.", tmp_path)
    turn = _turn("Open my local file report.md")
    assert turn is not None and turn.searched
    assert "I found report.md" in turn.reply
    assert _stored_key().startswith("localfile-")


@pytest.mark.parametrize("prompt", [
    "Open https://example.test/report.md", "Open example.com", "Open example.test/report.md",
    "Open settings", "Open my calendar", "Open my email",
])
def test_bare_open_non_file_prompts_are_unchanged(folders: Path, prompt: str) -> None:
    assert _turn(prompt) is None


@pytest.mark.parametrize("prompt", ["Open my report.md", "Open the report.md"])
def test_old_determiner_shortcut_still_works(folders: Path, prompt: str) -> None:
    (folders / "report.md").write_text("Synthetic report.")
    turn = _turn(prompt)
    assert turn is not None and "I found report.md" in turn.reply
