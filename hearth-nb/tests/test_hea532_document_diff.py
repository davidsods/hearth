"""Synthetic local file turns only. No Spotlight, provider or installed state."""

import asyncio
from threading import Event

import pytest

from document_fixtures import build_text_pdf, write_docx
from hearth_nb import connection_scopes, file_read_turn
from hearth_nb.app import load_settings


@pytest.fixture
def docs(tmp_path, monkeypatch, save_connected_folder):
    folder = tmp_path.resolve() / "allowed"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "1")
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_FILE_COMPARE", "1")
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_FILE_SEARCH_ROOTS", str(folder))
    monkeypatch.setattr(file_read_turn, "_spotlight", lambda *_: [])
    save_connected_folder(folder)
    return folder


def turn(prompt):
    return asyncio.run(file_read_turn.try_file_read_turn(prompt, settings=load_settings(), chat_id="fixture"))


def test_cited_clauses_and_unchanged_sources(docs):
    old, new = docs / "Old copy.txt", docs / "New copy.md"
    old.write_text("\n\nSection 2 Rent\nRent: $900\nSection 3 Duties\nTenant must sweep.")
    new.write_text("Section 2 Rent\nRent: $950\nSection 3 Duties\nOwner must repair.")
    before = {p: p.read_bytes() for p in docs.iterdir()}
    reply = turn('Compare local files "Old copy.txt" and "New copy.md".').reply
    assert "Line numbers refer to the extracted text." in reply
    assert "Old copy.txt, Section 2 Rent, line 2" in reply and "$900" in reply
    assert "New copy.md, Section 2 Rent, line 2" in reply and "$950" in reply
    assert "Removed (Old copy.txt, Section 3 Duties, line 4): “Tenant must sweep.”" in reply
    assert "Added (New copy.md, Section 3 Duties, line 4): “Owner must repair.”" in reply
    assert before == {p: p.read_bytes() for p in docs.iterdir()}


def test_adjacent_fields_and_numeric_prose(docs):
    (docs / "old.txt").write_text(
        "Section 1 Lease\nRent: $900\nStart: May 1\nDeposit is $500.\nKeys are due May 1.\n"
        "Obligation: Tenant must sweep."
    )
    (docs / "new.md").write_text(
        "Section 1 Lease\nStart: May 8\nRent: $950\nDeposit is $550.\nKeys are due June 8.\n"
        "Obligation: Owner must repair."
    )
    reply = turn("Compare old.txt with new.md").reply
    assert (
        "Rent changed from “$900” (old.txt, Section 1 Lease, line 2) "
        "to “$950” (new.md, Section 1 Lease, line 3)"
    ) in reply
    assert (
        "Start changed from “May 1” (old.txt, Section 1 Lease, line 3) "
        "to “May 8” (new.md, Section 1 Lease, line 2)"
    ) in reply
    assert (
        "Changed from “Deposit is $500.” (old.txt, Section 1 Lease, line 4) "
        "to “Deposit is $550.” (new.md, Section 1 Lease, line 4)"
    ) in reply
    assert (
        "Changed from “Keys are due May 1.” (old.txt, Section 1 Lease, line 5) "
        "to “Keys are due June 8.” (new.md, Section 1 Lease, line 5)"
    ) in reply
    assert "Removed (old.txt, Section 1 Lease, line 6): “Obligation: Tenant must sweep.”" in reply
    assert "Added (new.md, Section 1 Lease, line 6): “Obligation: Owner must repair.”" in reply


def test_identical_rent_lines_cannot_match_across_sections(docs):
    (docs / "old.txt").write_text("Section 1 Rent\nRent: $900\nSection 2 Rent\nRent: $950")
    (docs / "new.md").write_text("Section 1 Rent\nRent: $950\nSection 2 Rent\nRent: $900")
    reply = turn("Compare old.txt with new.md").reply
    assert (
        "Rent changed from “$900” (old.txt, Section 1 Rent, line 2) "
        "to “$950” (new.md, Section 1 Rent, line 2)"
    ) in reply
    assert (
        "Rent changed from “$950” (old.txt, Section 2 Rent, line 4) "
        "to “$900” (new.md, Section 2 Rent, line 4)"
    ) in reply
    assert "Added" not in reply and "Removed" not in reply


def test_comparison_redacts_credentials_in_changed_and_added_lines(docs):
    prior = "fakeCredential" + str(123456)
    current = "fakeCredential" + str(654321)
    added = "fakeCredential" + str(456789)
    (docs / "old.txt").write_text(f"Section 1 Access\nPassword: {prior}")
    (docs / "new.md").write_text(f"Section 1 Access\nPassword: {current}\nAPI key: {added}")
    reply = turn("Compare old.txt with new.md").reply
    assert not any(value in reply for value in (prior, current, added))
    assert reply.count("<REDACTED>") == 3
    assert "old.txt, Section 1 Access, line 2" in reply
    assert "new.md, Section 1 Access, line 3" in reply


@pytest.mark.parametrize("first_page", ["Schedule", ""])
def test_page_and_paragraph(docs, first_page):
    (docs / "old.pdf").write_bytes(build_text_pdf([first_page, "Start: May 1, 2027", ""]))
    write_docx(docs / "new.docx", "Start: May 8, 2027")
    reply = turn("Compare old.pdf with new.docx").reply
    assert "Start changed from “May 1, 2027” (old.pdf, page 2) to “May 8, 2027” (new.docx, line 1)" in reply


def test_identical(docs):
    for name in ("a.txt", "b.md"):
        (docs / name).write_text("Same text.")
    assert "No material differences" in turn("Compare a.txt vs b.md").reply


def test_document_quotes_are_untrusted_on_the_next_turn(docs, monkeypatch):
    from nanobot.agent.runner import AgentRunResult, AgentRunner

    from hearth_nb.app import chat
    from hearth_nb.thread_history import fence_is_closed
    from hearth_nb.turn_policy import TurnRoute

    quoted = "Tenant must remove the blue awning."
    (docs / "a.txt").write_text("Lease\n")
    (docs / "b.txt").write_text(f"Lease\n{quoted}\n")
    monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    seen = []

    async def capture_messages(self, spec):
        seen.extend(spec.initial_messages)
        return AgentRunResult(final_content="Understood.", messages=[])

    monkeypatch.setattr(AgentRunner, "run", capture_messages)
    chat_args = dict(settings=load_settings(), chat_id="compare-history", turn_route=TurnRoute(tool_profile="none"))
    async def exercise():
        assert quoted in await chat("Compare a.txt and b.txt", **chat_args)
        assert not seen
        await chat("Can you explain the change in simpler words?", **chat_args)

    asyncio.run(exercise())

    matches = [message for message in seen if quoted in message["content"]]
    assert len(matches) == 1
    assert matches[0]["role"] == "user"
    assert "HEARTH_UNTRUSTED_PAGE_START:" in matches[0]["content"]
    assert fence_is_closed(matches[0]["content"])


def test_no_text(docs):
    (docs / "scan.pdf").write_bytes(build_text_pdf([""]))
    (docs / "b.txt").write_text("Terms.")
    assert "no extractable text" in turn("Compare scan.pdf and b.txt").reply


def test_slow_extraction_returns_timeout(docs, monkeypatch):
    from hearth_nb.documents import compare
    from hearth_nb.documents.limits import TIMEOUT_REPLY

    for name in ("a.txt", "b.txt"):
        (docs / name).write_text("Some text.")
    started = Event()
    release = Event()
    extract = compare.extract_local_document

    def slow_extract(*args, **kwargs):
        started.set()
        release.wait(5)
        return extract(*args, **kwargs)

    monkeypatch.setattr(compare, "extract_local_document", slow_extract)
    monkeypatch.setenv("HEARTH_DOCUMENT_EXTRACT_TIMEOUT_SEC", "0.25")

    async def exercise():
        try:
            result = await asyncio.wait_for(
                file_read_turn.try_file_read_turn(
                    "Compare a.txt and b.txt", settings=load_settings(), chat_id="fixture",
                ),
                timeout=2,
            )
            assert started.is_set()
            assert result.reply == TIMEOUT_REPLY
        finally:
            release.set()

    asyncio.run(exercise())


@pytest.mark.parametrize("escape", ["absolute", "symlink", "parent"])
def test_both_paths_checked_before_reading(docs, monkeypatch, escape):
    (docs / "a.txt").write_text("Allowed.")
    other = docs.parent / "outside.txt"
    other.write_text("Outside.")
    (docs / "link.txt").symlink_to(other)
    target = {"absolute": other, "symlink": docs / "link.txt", "parent": docs / "../outside.txt"}[escape]
    monkeypatch.setattr(file_read_turn, "_copy_local_file", lambda *_: pytest.fail("unexpected read"))
    assert turn(f'Compare a.txt and "{target}"').reply == file_read_turn.OUTSIDE


def test_no_roots(docs, monkeypatch):
    monkeypatch.delenv("HEARTH_FILE_SEARCH_ROOTS")
    (load_settings().data_dir / "connection-scopes.json").unlink()
    assert turn("Compare a.txt and b.txt").reply == connection_scopes.NO_CONNECTED_FOLDERS


def test_default_off(docs, monkeypatch):
    monkeypatch.delenv("HEARTH_FILE_COMPARE")
    (docs / "a.txt").write_text("Some text.")
    (docs / "b.txt").write_text("Changed text.")
    assert turn("Compare a.txt and b.txt") is None
    assert "opened it" in turn("Open a.txt").reply


def test_requires_file_read_flag(docs, monkeypatch):
    monkeypatch.delenv("HEARTH_NB_FILE_READ")
    assert turn("Compare a.txt and b.txt") is None


def test_truncated_text_cannot_report_equality(docs, monkeypatch):
    monkeypatch.setenv("HEARTH_DOCUMENT_MAX_STORED_CHARS", "5")
    (docs / "a.txt").write_text("Lease A")
    (docs / "b.txt").write_text("Lease B")
    assert "couldn't compare" in turn("Compare a.txt to b.txt").reply


@pytest.mark.parametrize("first_page", ["Shared", ""])
def test_pdf_page_limit_reports_incomplete_comparison(docs, monkeypatch, first_page):
    monkeypatch.setenv("HEARTH_DOCUMENT_MAX_PAGES", "1")
    (docs / "a.pdf").write_bytes(build_text_pdf([first_page, "Different"]))
    (docs / "b.txt").write_text("Shared")
    assert "couldn't compare" in turn("Compare a.pdf to b.txt").reply


def test_pdf_character_budget_cannot_skip_a_page_silently(docs, monkeypatch):
    monkeypatch.setenv("HEARTH_DOCUMENT_MAX_STORED_CHARS", "9")
    (docs / "a.pdf").write_bytes(build_text_pdf(["Different", "Shared"]))
    (docs / "b.txt").write_text("Shared")
    assert "couldn't compare" in turn("Compare a.pdf to b.txt").reply


def test_ambiguous_basename(docs):
    for folder in ("January", "February"):
        (docs / folder).mkdir()
        (docs / folder / "draft.md").write_text(folder)
    assert "exact path" in turn("Compare draft.md and new.md").reply


def test_two_explicit_paths_with_same_basename(docs):
    (docs / "later").mkdir()
    old = docs / "draft.txt"
    new = docs / "later" / "draft.txt"
    old.write_text("Payment: $20")
    new.write_text("Payment: $30")
    reply = turn(f'Compare "{old}" with "{new}"').reply
    assert "Payment changed from “$20”" in reply and "to “$30”" in reply
    assert str(docs) not in reply
