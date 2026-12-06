"""Hermetic document Q&A pipeline for hearth-nb (HEA-165)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from hearth_nb.app import load_settings
import hearth_nb.app as app_mod
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.documents.extract import extract_local_document
from hearth_nb.documents import ingest as ingest_mod
from hearth_nb.documents.limits import COULD_NOT_READ, TIMEOUT_REPLY, oversize_reply
from hearth_nb.documents import pipeline as pipeline_mod
from hearth_nb.documents.pipeline import (
    _DOCUMENT_TURN_FAILURE,
    deliver_inbound_document_turn,
    immediate_document_reply,
)
from hearth_nb.documents.types import InboundDocument
from hearth_nb.document_memory import document_memory_store
from hearth_nb.egress import maybe_install_egress_logger, stop_egress_sampler
from document_fixtures import build_text_pdf, write_docx, write_pptx, write_xlsx
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

BODY = "Budget is 42 dollars. UNIQUEBODYTOKEN"

_ROUNDTRIP_FIXTURES = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "roundtrip"
)


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _settings_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    for name in ("HEARTH_OLLAMA_NUM_CTX", "HEARTH_INSTALL_RAM_GB"):
        monkeypatch.delenv(name, raising=False)


def test_unsupported_and_oversize_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    monkeypatch_settings = settings
    exe = tmp_path / "bad.exe"
    exe.write_bytes(b"MZ")
    refused = immediate_document_reply(
        monkeypatch_settings,
        InboundDocument(
            filename="bad.exe",
            file_key="k1",
            preset_reason="unsupported",
        ),
    )
    assert refused == COULD_NOT_READ

    oversize = immediate_document_reply(
        monkeypatch_settings,
        InboundDocument(
            filename="big.pdf",
            file_key="k2",
            preset_reason="oversize",
        ),
    )
    assert oversize == oversize_reply(settings.document_max_bytes)

    result = extract_local_document(
        exe,
        filename=exe.name,
        mime_type=None,
        declared_bytes=2,
        max_bytes=1024,
        max_pages=5,
        max_stored_chars=10_000,
    )
    assert result.reason == "unsupported"


def _deliver_doc_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
    *,
    path: Path,
    filename: str,
    caption: str,
    model_reply: str,
) -> str:
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": model_reply}]))
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    return asyncio.run(
        deliver_inbound_document_turn(
            settings,
            f"chat-{filename}",
            caption,
            InboundDocument(
                filename=filename,
                file_key=filename,
                path=path,
                declared_bytes=path.stat().st_size,
            ),
        )
    )


def test_pdf_answered_from_extracted_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    fake_ollama.state.set_chat_script(
        ChatScript(replies=[{"content": "The budget is 42 dollars."}])
    )
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    path = tmp_path / "budget.pdf"
    path.write_bytes(build_text_pdf([BODY]))
    reply = asyncio.run(
        deliver_inbound_document_turn(
            settings,
            "chat-doc-1",
            "What is the budget?",
            InboundDocument(
                filename="budget.pdf",
                file_key="file-1",
                path=path,
                declared_bytes=path.stat().st_size,
            ),
        )
    )
    assert "I read budget.pdf (the full text)." in reply
    assert "42" in reply
    assert not path.exists()
    prompt = fake_ollama.state.chat_requests[0]["messages"][-1]["content"]
    assert "UNIQUEBODYTOKEN" in prompt
    assert "DOCUMENT_START" in prompt
    assert "tools" not in fake_ollama.state.chat_requests[0]


@pytest.mark.parametrize(
    ("fixture_name", "caption", "token"),
    [
        (
            "hearth-roundtrip-sample.txt",
            "Reply with exactly: hearth-roundtrip-doc-txt",
            "hearth-roundtrip-doc-txt",
        ),
        (
            "hearth-roundtrip-sample.pdf",
            "Reply with exactly: hearth-roundtrip-doc-pdf",
            "hearth-roundtrip-doc-pdf",
        ),
    ],
)
def test_exact_reply_caption_still_reaches_compose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
    fixture_name: str,
    caption: str,
    token: str,
) -> None:
    """HEA-180: standalone exact-reply captions must not drop a just-ingested excerpt."""
    fixture = _ROUNDTRIP_FIXTURES / fixture_name
    assert fixture.is_file()
    work = tmp_path / fixture_name
    work.write_bytes(fixture.read_bytes())
    expected = f"Reply with exactly: {token}"
    reply = _deliver_doc_turn(
        tmp_path,
        monkeypatch,
        fake_ollama,
        path=work,
        filename=fixture_name,
        caption=caption,
        model_reply=expected,
    )
    assert reply != COULD_NOT_READ
    assert f"I read {fixture_name}" in reply
    assert token in reply
    prompt = fake_ollama.state.chat_requests[-1]["messages"][-1]["content"]
    assert token in prompt
    assert "DOCUMENT_START" in prompt


@pytest.mark.parametrize(
    ("filename", "writer", "model_reply"),
    [
        ("budget.docx", lambda p: write_docx(p, BODY), "The budget is 42 dollars."),
        (
            "budget.xlsx",
            lambda p: write_xlsx(
                p,
                [
                    ["Budget", "Amount"],
                    ["Total", "42 dollars"],
                    ["Token", "UNIQUEBODYTOKEN"],
                ],
            ),
            "The budget is 42 dollars.",
        ),
        ("budget.pptx", lambda p: write_pptx(p, [BODY]), "The budget is 42 dollars."),
    ],
)
def test_office_fixtures_extract_and_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
    filename: str,
    writer: object,
    model_reply: str,
) -> None:
    path = tmp_path / filename
    writer(path)  # type: ignore[operator]
    reply = _deliver_doc_turn(
        tmp_path,
        monkeypatch,
        fake_ollama,
        path=path,
        filename=filename,
        caption="What is the budget?",
        model_reply=model_reply,
    )
    assert f"I read {filename} (the full text)." in reply
    assert "42" in reply
    assert not path.exists()
    prompt = fake_ollama.state.chat_requests[-1]["messages"][-1]["content"]
    assert "UNIQUEBODYTOKEN" in prompt
    assert "DOCUMENT_START" in prompt


def test_pdf_page_cap_and_declared_oversize_enforced(tmp_path: Path) -> None:
    path = tmp_path / "pages.pdf"
    path.write_bytes(
        build_text_pdf(["page one", "page two secret", "page three secret"])
    )
    result = extract_local_document(
        path,
        filename=path.name,
        mime_type=None,
        declared_bytes=None,
        max_bytes=1024 * 1024,
        max_pages=2,
        max_stored_chars=50_000,
    )
    assert result.ok
    assert result.pages_total == 3
    joined = "\n".join(result.segments)
    assert "page two secret" in joined
    assert "page three secret" not in joined

    big = extract_local_document(
        path,
        filename=path.name,
        mime_type=None,
        declared_bytes=path.stat().st_size + 1,
        max_bytes=1024,
        max_pages=5,
        max_stored_chars=10_000,
    )
    assert big.reason == "oversize"


def test_extract_timeout_returns_clear_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    def _slow(*_args, **_kwargs):
        time.sleep(2)
        raise AssertionError("should have timed out")

    monkeypatch.setattr(ingest_mod, "extract_local_document", _slow)
    _settings_env(monkeypatch, tmp_path, "http://127.0.0.1:9")
    monkeypatch.setenv("HEARTH_DOCUMENT_EXTRACT_TIMEOUT_SEC", "0.2")
    settings = load_settings()
    path = tmp_path / "notes.txt"
    path.write_text("hello", encoding="utf-8")
    memory = document_memory_store(settings.data_dir)
    outcome = asyncio.run(
        ingest_mod.ingest_inbound_document(
            settings,
            memory,
            "chat-timeout",
            "Summarize",
            InboundDocument(filename="notes.txt", file_key="t", path=path),
        )
    )
    assert outcome.user_message == TIMEOUT_REPLY
    assert not outcome.ok


def _approval_gate(tmp_path: Path) -> ApprovalGate:
    db = tmp_path / "approvals.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    return ApprovalGate(PendingApprovalStore(db))


def _pdf_document(path: Path) -> InboundDocument:
    return InboundDocument(
        filename="budget.pdf",
        file_key="gate-test",
        path=path,
        declared_bytes=path.stat().st_size,
    )


def test_document_turn_reminders_on_reaches_model_with_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "true")
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    path = tmp_path / "budget.pdf"
    path.write_bytes(build_text_pdf([BODY]))
    captured: list[dict[str, object]] = []

    real_build = app_mod.build_routed_tool_registry

    def _spy(*args: object, **kwargs: object):
        captured.append(dict(kwargs))
        return real_build(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(app_mod, "build_routed_tool_registry", _spy)
    gate = _approval_gate(tmp_path)
    reply = asyncio.run(
        deliver_inbound_document_turn(
            settings,
            "chat-reminders",
            "Summarize",
            _pdf_document(path),
            approval_gate=gate,
        )
    )
    assert reply
    assert _DOCUMENT_TURN_FAILURE not in reply
    assert fake_ollama.state.chat_requests
    assert captured
    assert captured[0]["gate"] is gate


def test_document_turn_skills_on_reaches_model_with_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    monkeypatch.setenv("HEARTH_NB_SKILLS_ENABLED", "1")
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    path = tmp_path / "budget.pdf"
    path.write_bytes(build_text_pdf([BODY]))
    captured: list[dict[str, object]] = []

    real_build = app_mod.build_routed_tool_registry

    def _spy(*args: object, **kwargs: object):
        captured.append(dict(kwargs))
        return real_build(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(app_mod, "build_routed_tool_registry", _spy)
    gate = _approval_gate(tmp_path)
    reply = asyncio.run(
        deliver_inbound_document_turn(
            settings,
            "chat-skills",
            "Summarize",
            _pdf_document(path),
            approval_gate=gate,
        )
    )
    assert reply
    assert fake_ollama.state.chat_requests
    assert captured
    assert captured[0]["gate"] is gate


def test_document_turn_missing_gate_returns_visible_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "true")
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    path = tmp_path / "budget.pdf"
    path.write_bytes(build_text_pdf([BODY]))
    monkeypatch.setattr(pipeline_mod, "approval_gate_for", lambda _s: None)

    reply = asyncio.run(
        deliver_inbound_document_turn(
            settings,
            "chat-no-gate",
            "Summarize",
            _pdf_document(path),
            approval_gate=None,
        )
    )
    assert reply == _DOCUMENT_TURN_FAILURE
    assert not fake_ollama.state.chat_requests


def test_document_turn_no_egress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    import hearth_nb.egress_logger as egress_mod

    log_path = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log_path))
    stop_egress_sampler()
    monkeypatch.setattr(egress_mod, "_hook_installed", False, raising=False)
    monkeypatch.setattr(egress_mod, "_log_path", None, raising=False)
    maybe_install_egress_logger()

    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    path = tmp_path / "note.pdf"
    path.write_bytes(build_text_pdf([BODY]))
    asyncio.run(
        deliver_inbound_document_turn(
            settings,
            "chat-doc-2",
            "Summarize",
            InboundDocument(
                filename="note.pdf",
                file_key="f2",
                path=path,
                declared_bytes=path.stat().st_size,
            ),
        )
    )
    rows = [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    tool_starts = [r for r in rows if r.get("kind") == "tool" and r.get("phase") == "start"]
    assert not tool_starts
    for row in rows:
        host = str(row.get("host") or "")
        if host:
            assert host in {"127.0.0.1", "::1", "localhost"}