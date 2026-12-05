"""Hermetic document Q&A pipeline for hearth-nb (HEA-165)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from hearth_nb.app import load_settings
from hearth_nb.documents.extract import extract_local_document
from hearth_nb.documents.limits import COULD_NOT_READ, oversize_reply
from hearth_nb.documents.pipeline import deliver_inbound_document_turn, immediate_document_reply
from hearth_nb.documents.types import InboundDocument
from hearth_nb.egress import maybe_install_egress_logger, stop_egress_sampler
from tests.document_fixtures import build_text_pdf
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

BODY = "Budget is 42 dollars. UNIQUEBODYTOKEN"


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