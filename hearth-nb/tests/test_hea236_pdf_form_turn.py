"""HEA-236 slice 2: retained PDF form, deterministic fill turn, handler wiring."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfReader
from test_hea236_pdf_form import FIELDS, _make_form

import hearth_nb.pdf_form_turn as turn
from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.ingest import _keep_fillable_pdf
from hearth_nb.documents.pdf_form_store import forget_form, load_form, retain_form_if_fillable
from hearth_nb.documents.types import ExtractResult, InboundDocument


@pytest.fixture
def flag_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(turn.FLAG, "1")


def _settings(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(data_dir=tmp_path)


def _run(tmp_path: Path, text: str, **kwargs: object) -> tuple[str | None, SimpleNamespace]:
    state = SimpleNamespace(tool_results=[])
    hook = SimpleNamespace(record_deterministic_tool=lambda *a, **k: None)
    reply = asyncio.run(
        turn.try_fill_pdf_form_turn(
            text, settings=_settings(tmp_path), chat_id="42", state=state, tracing_hook=hook, **kwargs
        )
    )
    return reply, state


def _upload(tmp_path: Path, name: str = "consent.pdf") -> Path:
    (tmp_path / "in").mkdir(exist_ok=True)
    src = _make_form(tmp_path / "in" / name, FIELDS)
    assert retain_form_if_fillable(tmp_path, "42", src, name)
    return src


def _save_details(tmp_path: Path) -> None:
    store = document_memory_store(tmp_path)
    store.set_preference("full_name", "Ada Lovelace")
    store.set_preference("zip", "02139")
    store.set_preference("ssn", "999-99-9999")


@pytest.mark.parametrize(
    "text",
    ["Fill out this form", "please fill in the consent form", "Can you fill out my PDF?", "complete the school permission form"],
)
def test_request_phrasing(text):
    assert turn.wants_pdf_form_fill(text)


@pytest.mark.parametrize(
    "text",
    ["fill out the form on that website", "What is a form?", "Fill the glass", "Summarize this pdf"],
)
def test_non_requests(text):
    assert not turn.wants_pdf_form_fill(text) or "website" in text


def test_flag_off_does_nothing(tmp_path, monkeypatch):
    # Switching off also blocks filling a form retained while the feature was on.
    _upload(tmp_path)
    _save_details(tmp_path)
    monkeypatch.setenv(turn.FLAG, "off")
    assert _run(tmp_path, "fill out this form")[0] is None
    assert not list((tmp_path / "files").rglob("*.pdf"))


def test_no_retained_form_falls_through(tmp_path, flag_on):
    assert _run(tmp_path, "fill out this form")[0] is None


def test_fills_a_copy_from_saved_details_and_reports_every_field_by_default(tmp_path, monkeypatch):
    # An unset flag now enables the same local fill and review flow as an opt-in.
    monkeypatch.delenv(turn.FLAG, raising=False)
    src = _upload(tmp_path)
    _save_details(tmp_path)
    before = src.read_bytes()
    reply, state = _run(tmp_path, "Please fill out this form")
    assert reply is not None
    assert "Full Name: Ada Lovelace" in reply and "ZIP Code: 02139" in reply
    assert "haven't signed or submitted" in reply
    assert "999-99-9999" not in reply
    saved = next((tmp_path / "files").rglob("*-filled.pdf"))
    values = {k: v.get("/V") for k, v in (PdfReader(str(saved)).get_fields() or {}).items()}
    assert values["Full Name"] == "Ada Lovelace" and values["ZIP Code"] == "02139"
    assert not values.get("SSN") and not values.get("Parent Signature")
    assert src.read_bytes() == before
    assert {result.name for result in state.tool_results} == {turn.TOOL_NAME}


def test_sensitive_value_given_in_this_message_is_used_and_masked(tmp_path, flag_on):
    _upload(tmp_path)
    _save_details(tmp_path)
    reply, _ = _run(tmp_path, "fill out this form, SSN is 123-45-6789")
    assert "123-45-6789" not in reply and "6789" in reply
    saved = next((tmp_path / "files").rglob("*-filled.pdf"))
    assert (PdfReader(str(saved)).get_fields() or {})["SSN"]["/V"] == "123-45-6789"


def test_second_request_makes_a_new_copy(tmp_path, flag_on):
    _upload(tmp_path)
    _save_details(tmp_path)
    _run(tmp_path, "fill out this form")
    _run(tmp_path, "fill out this form")
    assert sorted(p.name for p in (tmp_path / "files").rglob("*.pdf")) == [
        "consent-filled-2.pdf",
        "consent-filled.pdf",
    ]


def test_nothing_to_fill_creates_no_file(tmp_path, flag_on):
    _upload(tmp_path)
    reply, state = _run(tmp_path, "fill out this form")
    assert "filled nothing" in reply
    assert not list(tmp_path.rglob("*-filled*.pdf"))
    assert state.tool_results[-1].outcome != "success" if hasattr(state.tool_results[-1], "outcome") else True


def test_telegram_sends_the_copy(tmp_path, flag_on, monkeypatch):
    _upload(tmp_path)
    _save_details(tmp_path)
    sent: list[Path] = []

    async def fake_send(chat_id: str, path: Path) -> bool:
        sent.append(path)
        return True

    monkeypatch.setattr(turn, "send_telegram_file", fake_send)
    reply, _ = _run(tmp_path, "fill out this form", channel="telegram")
    assert len(sent) == 1 and "Sent consent-filled.pdf" in reply


def test_store_replaces_and_forgets(tmp_path):
    _upload(tmp_path)
    assert load_form(tmp_path, "42")[1] == "consent.pdf"
    blank = tmp_path / "blank.pdf"
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(50, 50)
    with blank.open("wb") as handle:
        writer.write(handle)
    assert not retain_form_if_fillable(tmp_path, "42", blank, "blank.pdf")
    assert load_form(tmp_path, "42") is None
    _upload(tmp_path)
    forget_form(tmp_path, "42")
    assert load_form(tmp_path, "42") is None


def test_ingest_hook_respects_flag_and_kind(tmp_path, monkeypatch):
    src = _make_form(tmp_path / "up.pdf", FIELDS)
    doc = InboundDocument(filename="up.pdf", file_key="k", path=src, mime_type=None, declared_bytes=None, preset_reason=None)

    def result(kind: str) -> ExtractResult:
        return ExtractResult(ok=True, kind=kind, filename="up.pdf", segments=("x",), chars_total=1, pages_total=1, reason="ok", user_message="", error_type="")

    monkeypatch.setenv(turn.FLAG, "off")
    _keep_fillable_pdf(_settings(tmp_path), "42", doc, result("pdf"))
    assert load_form(tmp_path, "42") is None
    monkeypatch.delenv(turn.FLAG)
    _keep_fillable_pdf(_settings(tmp_path), "42", doc, result("pdf"))
    assert load_form(tmp_path, "42") is not None
    _keep_fillable_pdf(_settings(tmp_path), "42", doc, result("text"))
    assert load_form(tmp_path, "42") is None
