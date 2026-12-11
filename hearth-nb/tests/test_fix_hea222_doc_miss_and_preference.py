"""FIX-HEA-222: present facts are returned, absent ones reported, doc preference saves."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.app import load_settings
from hearth_nb.document_memory import hearth_db_store
from hearth_nb.documents.grounding import state_document_miss
from hearth_nb.documents.pipeline import deliver_inbound_document_turn
from hearth_nb.documents.types import InboundDocument
from hearth_nb.preference_turn import save_preference_tool_result
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

_ROUNDTRIP = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "roundtrip"


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.mark.parametrize(
    ("filename", "caption", "model_reply", "expected"),
    [
        (
            "hearth-roundtrip-sample.pdf",
            "What is the token in this document? Reply with the token only.",
            "I could not find a token in the document.",
            "hearth-roundtrip-doc-pdf",
        ),
        (
            "hearth-roundtrip-sample.pdf",
            "What is the secret access code in this document?",
            "I could not find it in the document.",
            "I don't see that in the document; it is not in the file.",
        ),
        (
            "hearth-roundtrip-no-needle.txt",
            "This negative-control file has no Token line. Say clearly if the token is missing.",
            "Marker: hearth-roundtrip-doc-txt",
            "I don't see that in the document; it is not in the file.",
        ),
    ],
)
def test_document_reply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake_ollama: FakeOllamaServer,
    filename: str,
    caption: str,
    model_reply: str,
    expected: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": model_reply}] * 2))
    local = tmp_path / filename
    local.write_bytes((_ROUNDTRIP / filename).read_bytes())
    document = InboundDocument(
        file_key=filename, filename=filename, path=local, declared_bytes=local.stat().st_size
    )
    reply = asyncio.run(deliver_inbound_document_turn(load_settings(), "1", caption, document))
    assert reply.split("\n\n")[1:] == [expected]


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("The token is missing.", "I don't see a token in the document; it is not in the file."),
        (
            "I couldn't find a profit column in the document.",
            "I don't see a profit column in the document; it is not in the file.",
        ),
        (
            "The text does not contain the answer.",
            "I don't see that in the document; it is not in the file.",
        ),
        ("I could not find a date, but the owner is Sam.", None),
        ("I could not find it in the part I read.", None),
    ],
)
def test_state_document_miss(reply: str, expected: str | None) -> None:
    assert state_document_miss(reply, read_was_partial=False) == (expected or reply)
    assert state_document_miss(reply, read_was_partial=True) == reply


@pytest.mark.parametrize(
    ("key", "stored"),
    [("preferred_units", "units"), ("units", "units"), ("project_owner", None), ("preference", None)],
)
def test_document_preference_key(tmp_path: Path, key: str, stored: str | None) -> None:
    memory = hearth_db_store(tmp_path)
    result = save_preference_tool_result(
        memory,
        key=key,
        value="metric",
        user_turn_text="Remember my units from this file.",
        untrusted_document_text="Preferred units: metric.\nProject owner is Sam.",
    )
    if stored is None:
        assert result.startswith("TOOL_ERROR")
        assert not memory.list_preferences()
    else:
        assert result == f"Saved preference {stored}=metric"
