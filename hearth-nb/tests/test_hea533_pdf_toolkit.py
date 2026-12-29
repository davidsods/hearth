"""Merge, split, inspect and redact PDFs, end to end through chat (HEA-533). Synthetic files only."""

import asyncio
import hashlib
import os
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from hearth_nb import app, pdf_toolkit
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.documents.pdf_tools import PdfToolError
from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
from hearth_nb.turn_policy import route_turn
from document_fixtures import build_text_pdf

_CHAT, _USER = "hea533-chat", "12345"
_LEASE = ["Tenant Jane Example SSN 123-45-6789", "Call (212) 555-0142 or jane@sample.com", "Rent is due on the first", "Signed Jane Example"]


@pytest.fixture
def local(monkeypatch, tmp_path):
    folder = tmp_path / "allowed"
    folder.mkdir()
    for name, value in {
        "HOME": str(tmp_path), "HEARTH_DATA_DIR": str(tmp_path / "data"), "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:9",
        "HEARTH_NB_CONNECTION_SCOPES": "0",
        "HEARTH_EGRESS_EVAL_MODE": "1", "HEARTH_FILE_SEARCH_ROOTS": str(folder), "HEARTH_NB_FILE_READ": "1", pdf_toolkit.FLAG: "1",
        "HEARTH_NB_PERSISTED_APPROVALS_ENABLED": "0", "HEARTH_NB_CONFIRM_BUTTONS_ENABLED": "0",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setattr("hearth_nb.file_read_turn._spotlight", lambda *_: [])

    async def route(text, *_args, **_kwargs):
        return route_turn(text)

    monkeypatch.setattr(app, "resolve_turn_route", route)
    settings = app.load_settings()
    (folder / "lease.pdf").write_bytes(build_text_pdf(_LEASE))
    (folder / "rules.pdf").write_bytes(build_text_pdf(["House rules"]))
    (folder / "Sample Tax 2025.pdf").write_bytes(build_text_pdf(["Tax A", "Tax B"]))
    (tmp_path / "private.pdf").write_bytes(build_text_pdf(["Outside"]))
    return SimpleNamespace(settings=settings, gate=approval_gate_for(settings), folder=folder, tmp=tmp_path)


def _say(local, text, user=_USER):
    return asyncio.run(app.chat(text, settings=local.settings, chat_id=_CHAT, user_id=user, approval_gate=local.gate, source_message_id="11"))


def _confirm(local, reply, answer="yes"):
    pending = local.gate.get_pending(_CHAT)
    mark_confirm_delivered_after_send(local.gate, _CHAT, pending.action_id, user_id=_USER, sent_text=reply)
    return _say(local, answer)


def _made(local):
    return {path.name: [page.extract_text().strip() for page in PdfReader(path).pages] for path in sorted((local.tmp / "data" / "files").rglob("*.pdf"))}


def _originals(local):
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in local.folder.iterdir()}


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_merge_waits_for_yes(local, answer):
    before = _originals(local)
    reply = _say(local, "Merge rules.pdf and lease.pdf")
    assert "1. rules.pdf (1 page)\n2. lease.pdf (4 pages)" in reply and "rules-merged.pdf" in reply and not _made(local)
    done = _confirm(local, reply, answer)
    assert _originals(local) == before
    if answer == "no":
        assert not _made(local)
        return
    assert "Saved rules-merged.pdf" in done and _made(local) == {"rules-merged.pdf": ["House rules", *_LEASE]}
    [path] = (local.tmp / "data" / "files").rglob("*.pdf")
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(("text", "order"), [
    ("combine lease.pdf, rules.pdf and Sample Tax 2025.pdf into Move In.pdf", ["lease.pdf", "rules.pdf", "Sample Tax 2025.pdf"]),
    ("merge rules.pdf and \"Sample Tax 2025.pdf\"", ["rules.pdf", "Sample Tax 2025.pdf"]),
    ("append rules.pdf to lease.pdf", ["lease.pdf", "rules.pdf"]),
    ("add rules.pdf to the front of lease.pdf", None),
    ("put \"Sample Tax 2025.pdf\" and rules.pdf together", ["Sample Tax 2025.pdf", "rules.pdf"]),
])
def test_merge_order(local, text, order):
    reply = _say(local, text)
    if order:
        assert [reply.index(f"{i}. {name}") for i, name in enumerate(order, 1)] and ("Move In.pdf" in reply) == ("Move In" in text)


@pytest.mark.parametrize(("text", "expected"), [
    ("extract pages 2-3 from lease.pdf", {"lease-pages-2-3.pdf": _LEASE[1:3]}),
    ("Extract page 1 and 3 to the end of lease.pdf", {"lease-pages-1_3-4.pdf": [_LEASE[0], *_LEASE[2:]]}),
    ("save the last two pages of lease.pdf as end.pdf", {"end.pdf": _LEASE[2:]}),
    ("pull out the first and last pages of lease.pdf", {"lease-pages-1_4.pdf": [_LEASE[0], _LEASE[3]]}),
    ("Extract page 2 from Sample Tax 2025.pdf", {"Sample Tax 2025-pages-2.pdf": ["Tax B"]}),
    ("remove page 3 from lease.pdf", {"lease-pages.pdf": [_LEASE[0], _LEASE[1], _LEASE[3]]}),
    ("split lease.pdf after page 1", {"lease-page-1.pdf": _LEASE[:1], "lease-pages-2-4.pdf": _LEASE[1:]}),
    ("split lease.pdf into pages 1-3 and 4", {"lease-page-4.pdf": _LEASE[3:], "lease-pages-1-3.pdf": _LEASE[:3]}),
    ("split lease.pdf in half", {"lease-pages-1-2.pdf": _LEASE[:2], "lease-pages-3-4.pdf": _LEASE[2:]}),
    ("split lease.pdf every 3 pages", {"lease-pages-1-3.pdf": _LEASE[:3], "lease-page-4.pdf": _LEASE[3:]}),
    ("split Sample Tax 2025.pdf into single pages", {"Sample Tax 2025-page-1.pdf": ["Tax A"], "Sample Tax 2025-page-2.pdf": ["Tax B"]}),
])
def test_pages(local, text, expected):
    before = _originals(local)
    reply = _say(local, text)
    assert "need your approval" in reply and not _made(local), reply
    assert "Saved" in _confirm(local, reply)
    assert _made(local) == expected and _originals(local) == before


@pytest.mark.parametrize(("text", "said"), [
    ("extract pages 3-9 from lease.pdf", "has 4 pages"),
    ("extract pages 4-2 from lease.pdf", "has 4 pages"),
    ("extract pages from lease.pdf", "wasn't sure which pages"),
    ("extract pages 1-3 except 2 from lease.pdf", "wasn't sure which pages"),
    ("extract the odd pages from lease.pdf", None),
    ("split rules.pdf", "nothing to split"),
    ("split lease.pdf after page 4", "can't split there"),
    ("merge lease.pdf", None),
    ("merge pages 1-2 of lease.pdf with rules.pdf", "extract them first"),
    ("merge these pdfs", "Which PDF?"),
    ("redact this pdf", "Which PDF?"),
    ("merge lease.pdf and missing.pdf", "couldn't find a file called missing.pdf"),
    ("redact lease.pdf", "What should I redact?"),
    ("redact names from lease.pdf", "wasn't sure what to redact for \"names\""),
    ("redact SSNs and birthdays from lease.pdf", "birthdays"),
    ("redact all personal information in lease.pdf", "wasn't sure what to redact"),
    ("redact Jane's birthday from lease.pdf", "wasn't sure"),
    ("redact SSNs before I send it and birthdays from lease.pdf", "birthdays"),
    ("redact everything except the rent in lease.pdf", "leave in"),
    ("redact the SSN on page 1 of lease.pdf", "whole PDF"),
    ("redact card numbers from lease.pdf", "didn't find account or card numbers in lease.pdf"),
])
def test_asks_or_refuses_and_makes_nothing(local, text, said):
    reply = _say(local, text)
    assert local.gate.get_pending(_CHAT) is None and not _made(local)
    assert said is None or said in reply, reply


def test_outside_the_allowed_folders(local):
    for text in (f"merge {local.tmp / 'private.pdf'} and lease.pdf", f"redact SSNs from {local.tmp / 'private.pdf'}"):
        assert "outside the folders" in _say(local, text)
    assert "couldn't find" in _say(local, "split private.pdf")
    os.symlink(local.tmp / "private.pdf", local.folder / "link.pdf")
    _say(local, "merge link.pdf and lease.pdf")
    assert local.gate.get_pending(_CHAT) is None and not _made(local)


def test_redaction_leaves_no_text(local):
    before = _originals(local)
    reply = _say(local, 'Redact SSNs, phone numbers, emails and "Jane Example" from lease.pdf')
    for part in ("- 1 Social Security number", "- 1 phone number", "- 1 email address", '- "Jane Example", 2 times', "On pages 1-2, 4 of 4", "will be a picture"):
        assert part in reply, reply
    assert "123-45-6789" not in reply and "555-0142" not in reply
    done = _confirm(local, reply)
    assert "Saved lease-redacted.pdf" in done and "Look it over" in done
    assert _made(local) == {"lease-redacted.pdf": ["", "", "", ""]} and _originals(local) == before
    [path] = (local.tmp / "data" / "files").rglob("*.pdf")
    assert not any(secret in path.read_bytes() for secret in (b"Jane", b"123-45", b"555-0142", b"sample.com"))


@pytest.mark.parametrize(("rest", "kinds", "terms"), [
    ("Redact my SSN from \x00", ("ssn",), ()),
    ("black out all the email addresses and phone numbers in \x00 please", ("email", "phone"), ()),
    ("redact \x00: social security numbers, bank account numbers", ("ssn", "account"), ()),
    ("In \x00, redact account and routing numbers", ("account",), ()),
    ("Remove \"rent is due\" from \x00", (), ("rent is due",)),
    ("Get rid of the phone number in \x00", ("phone",), ()),
    ("Can you redact the name Jane Example from \x00?", (), ("Jane Example",)),
    ("redact SSN 123-45-6789 in \x00", (), ("123-45-6789",)),
    ("black out the tenant's social security number in \x00", ("ssn",), ()),
    ("redact Jane Example's phone number and email from \x00", ("phone", "email"), ()),
    ("Please redact any phone numbers in \x00 before I send it", ("phone",), ()),
    ("take \"Sample lease\" out of \x00", (), ("Sample lease",)),
    ("redact Bank of Sample's name and jane@sample.com from \x00", (), ("jane@sample.com", "Bank of Sample")),
])
def test_what_to_redact(rest, kinds, terms):
    targets = pdf_toolkit._targets(rest)
    assert targets.kinds == kinds and set(targets.terms) == set(terms)


def test_one_persons_number_means_all_of_them_and_says_so(local):
    assert "every one in the file" in _say(local, "redact Jane's phone number from lease.pdf")


def test_a_long_number_is_not_repeated_and_a_telling_file_name_is_dropped(local):
    (local.folder / "Jane Example.pdf").write_bytes(build_text_pdf(["Jane Example 000123456789"]))
    reply = _say(local, 'redact 000123456789 and Jane Example from "Jane Example.pdf"')
    assert "the number ending in 6789" in reply and "000123456789" not in reply and "save redacted.pdf" in reply


def test_a_file_changed_after_the_question_is_not_used(local):
    reply = _say(local, "redact SSNs from lease.pdf")
    (local.folder / "lease.pdf").write_bytes(build_text_pdf(["New 987-65-4321"]))
    assert "changed since you asked" in _confirm(local, reply) and not _made(local)


def test_a_folder_no_longer_allowed_is_not_read(local, monkeypatch):
    reply = _say(local, "merge lease.pdf and rules.pdf")
    monkeypatch.setattr(pdf_toolkit, "_roots", lambda: [])
    assert "outside" in _confirm(local, reply) and not _made(local)


def test_a_plan_that_finishes_late_leaves_no_approval(local, monkeypatch):
    import time

    plan, done = pdf_toolkit._plan, []

    def slow(*args):
        time.sleep(0.3)
        done.append(plan(*args))
        return done[0]

    monkeypatch.setattr(pdf_toolkit, "_plan", slow)
    monkeypatch.setattr(pdf_toolkit, "_TIMEOUT_S", 0.05)
    assert "took too long" in _say(local, "merge lease.pdf and rules.pdf")
    time.sleep(0.6)
    assert done and local.gate.get_pending(_CHAT) is None


def test_never_replaces_a_file(tmp_path):
    first, second = (pdf_toolkit._write_new(tmp_path, "a.pdf", data) for data in (b"1", b"2"))
    assert (first.name, second.name, first.read_bytes()) == ("a.pdf", "a-2.pdf", b"1")


def test_a_failed_save_leaves_no_part_behind(local, monkeypatch):
    write, calls = pdf_toolkit._write_new, []

    def fail_second(*args):
        calls.append(args)
        if len(calls) == 2:
            raise OSError("disk full")
        return write(*args)

    monkeypatch.setattr(pdf_toolkit, "_write_new", fail_second)
    assert "couldn't save" in _confirm(local, _say(local, "split lease.pdf in half")) and not _made(local)


@pytest.mark.parametrize("sent", [True, False])
def test_sent_in_telegram(local, monkeypatch, sent):
    paths = []

    async def send(chat_id, path):
        paths.append(path.name)
        return sent

    monkeypatch.setattr("hearth_nb.file_delivery.send_telegram_file", send)
    reply = _say(local, "split lease.pdf in half")
    payload = {**local.gate.get_pending(_CHAT).payload, "telegram": True, "_hearth_chat_id": _CHAT}
    assert "here" in pdf_toolkit.approval_summary(payload) and "need your approval" in reply
    done = local.gate._executors["save_pdf_copy"](payload)
    assert paths == ["lease-pages-1-2.pdf", "lease-pages-3-4.pdf"]
    assert ("Saved and sent 2 PDFs" in done) == sent and ("failed" in done) != sent


def test_a_redaction_i_could_not_fully_check_is_not_sent(local, monkeypatch):
    """A scan shows words that no text search finds. The copy stays on the Mac and says which page to look at (HEA-533 review)."""
    from PIL import Image, ImageDraw

    from hearth_nb.documents import pdf_tools

    scan = Image.new("RGB", (612, 792), "white")
    ImageDraw.Draw(scan).text((60, 60), "SSN 123-45-6789", fill="black", font_size=40)
    scan.save(local.tmp / "scan.pdf", resolution=72)
    (local.folder / "mixed.pdf").write_bytes(pdf_tools.assemble([(local.folder / "lease.pdf", [0]), (local.tmp / "scan.pdf", None)]))
    sent = []

    async def send(chat_id, path):
        sent.append(path)
        return True

    monkeypatch.setattr("hearth_nb.file_delivery.send_telegram_file", send)
    plan = pdf_toolkit._plan(SimpleNamespace(settings=local.settings, trace_channel="telegram"), "redact SSNs from mixed.pdf", "redact")
    asked = pdf_toolkit.approval_summary(plan)
    assert plan["telegram"] is False and "Page 2 has little or no text" in asked and "I won't send it here" in asked and "send it here:" not in asked
    pdf_toolkit.register_pdf_executor(local.gate, local.settings.data_dir)
    done = local.gate._executors["save_pdf_copy"]({**plan, "_hearth_chat_id": _CHAT})
    assert not sent and "may still show something private" in done and "Page 2" in done and _made(local) == {"mixed-redacted.pdf": ["", ""]}
    import pypdfium2

    [path] = (local.tmp / "data" / "files").rglob("*.pdf")
    with pypdfium2.PdfDocument(path) as made:
        shown = made[1].render(scale=1).to_pil().convert("L").crop((50, 50, 420, 120)).tobytes()
    assert min(shown) < 80 and shown.count(255) > len(shown) / 3  # the scan's words are still readable, which is why it isn't sent
    clean = pdf_toolkit._plan(SimpleNamespace(settings=local.settings, trace_channel="telegram"), "redact SSNs from lease.pdf", "redact")
    assert clean["telegram"] is True and not clean["unchecked"]


def test_page_count_and_details(local):
    reply = _say(local, "How many pages does lease.pdf have? how many pages")
    assert "lease.pdf has 4 pages." in reply and "8.5 x 11.0 in" in reply and "doesn't say who made it" in reply and local.gate.get_pending(_CHAT) is None


@pytest.mark.parametrize("text", [
    "Summarize lease.pdf", "What does page 2 of lease.pdf say?", "Remind me to merge lease.pdf and rules.pdf tomorrow", "Extract the total from lease.pdf",
    "don't merge lease.pdf and rules.pdf", "Fill out this pdf", "split the bill with Sam", "compare lease.pdf and rules.pdf", "remove milk from my list",
    "email lease.pdf to Sam", "How do people usually redact a PDF safely?", "What's the best way to merge PDFs?",
])
def test_leaves_other_turns_alone(local, text):
    ctx = SimpleNamespace(user_text=text, user_id=_USER, chat_id=_CHAT, handler_notes={}, settings=local.settings)
    assert not pdf_toolkit.should_run(ctx)


def test_flag_off_and_scheduled_runs(local, monkeypatch):
    ctx = SimpleNamespace(user_text="merge lease.pdf and rules.pdf", user_id=_USER, chat_id=_CHAT, handler_notes={}, settings=local.settings)
    assert pdf_toolkit.should_run(ctx)
    monkeypatch.setattr(pdf_toolkit, "scheduled_run_active", lambda: True)
    assert not pdf_toolkit.should_run(ctx)
    monkeypatch.undo()
    assert not pdf_toolkit.enabled() and not pdf_toolkit.should_run(ctx)


def test_locked_and_broken_files_are_said_plainly(local):
    (local.folder / "broken.pdf").write_text("nope")
    assert "isn't a PDF I can read" in _say(local, "split broken.pdf")
    with pytest.raises(PdfToolError):
        pdf_toolkit._page_groups("page 0", 3)
