"""HEA-170: same-thread document follow-ups behind HEARTH_NB_DOC_FOLLOWUP_ENABLED."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from hearth_nb.app import chat, load_settings
from hearth_nb.document_turn import document_view_for_chat_turn
from hearth_nb.documents import prompt as prompt_mod
from hearth_nb.documents.pipeline import deliver_inbound_document_turn
from hearth_nb.documents.types import InboundDocument
from hearth_nb.tracing import get_tracing
from hearth_nb.turn.handlers.agent_loop import AgentRunner
from hearth_nb.turn_policy import route_turn
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


def _settings_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    base_url: str,
    *,
    doc_followup: bool | None = None,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    if doc_followup is None:
        monkeypatch.delenv("HEARTH_NB_DOC_FOLLOWUP_ENABLED", raising=False)
    elif doc_followup:
        monkeypatch.setenv("HEARTH_NB_DOC_FOLLOWUP_ENABLED", "1")
    else:
        monkeypatch.setenv("HEARTH_NB_DOC_FOLLOWUP_ENABLED", "0")
    for name in ("HEARTH_OLLAMA_NUM_CTX", "HEARTH_INSTALL_RAM_GB"):
        monkeypatch.delenv(name, raising=False)


def _combined_user_prompt(fake_ollama: FakeOllamaServer) -> str:
    messages = fake_ollama.state.chat_requests[-1]["messages"]
    return "\n\n".join(
        str(m["content"]) for m in messages if m.get("role") == "user"
    )


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def test_doc_followup_flag_off_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url, doc_followup=None)
    assert load_settings().nb_doc_followup_enabled is False


def test_structure_followup_attaches_only_when_flag_on() -> None:
    stored = ("Part A. Part B. Part C says: revenue target is 9M.",)
    question = "what does section 3 say?"
    assert not prompt_mod.should_attach_stored_document(
        question,
        just_ingested=False,
        stored_segments=stored,
        doc_followup_enabled=False,
    )
    assert prompt_mod.should_attach_stored_document(
        question,
        just_ingested=False,
        stored_segments=stored,
        doc_followup_enabled=True,
    )


async def _seed_brief_document(
    settings: object, tmp_path: Path, fake_ollama: FakeOllamaServer, chat_id: str
) -> None:
    path = tmp_path / "brief.txt"
    path.write_text("The project owner is Sam.", encoding="utf-8")
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "Summary."}]))
    await deliver_inbound_document_turn(
        settings,  # type: ignore[arg-type]
        chat_id,
        "Please summarize this.",
        InboundDocument(
            filename="brief.txt",
            file_key="brief",
            path=path,
            declared_bytes=path.stat().st_size,
        ),
    )


def test_hea73_followup_parity_flag_off_still_attaches_term_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url, doc_followup=False)
    settings = load_settings()
    chat_id = "hea170-parity-off"

    async def _run() -> str:
        await _seed_brief_document(settings, tmp_path, fake_ollama, chat_id)
        fake_ollama.state.set_chat_script(
            ChatScript(replies=[{"content": "Sam owns the project."}])
        )
        return await chat("Who owns the project?", settings=settings, chat_id=chat_id)

    reply = asyncio.run(_run())
    combined = _combined_user_prompt(fake_ollama)
    assert "Sam" in prompt_mod.excerpt_from_rendered_document(combined)
    assert "Sam" in reply


def test_hea73_followup_same_thread_with_flag_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url, doc_followup=True)
    settings = load_settings()
    chat_id = "hea170-flag-on"

    async def _run() -> str:
        await _seed_brief_document(settings, tmp_path, fake_ollama, chat_id)
        fake_ollama.state.set_chat_script(
            ChatScript(replies=[{"content": "Sam owns the project."}])
        )
        return await chat("Who owns the project?", settings=settings, chat_id=chat_id)

    reply = asyncio.run(_run())
    combined = _combined_user_prompt(fake_ollama)
    assert "Sam" in prompt_mod.excerpt_from_rendered_document(combined)
    assert "I read brief.txt" in reply
    assert "Sam" in reply


def test_section_followup_turn_includes_stored_excerpt_when_flag_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url, doc_followup=True)
    settings = load_settings()
    path = tmp_path / "plan.pdf.txt"
    body = (
        "Section 1: intro.\n\nSection 2: context.\n\n"
        "Section 3: The implementation deadline is 15 April."
    )
    path.write_text(body, encoding="utf-8")
    chat_id = "hea170-section"

    async def _run() -> str:
        fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "Uploaded."}]))
        await deliver_inbound_document_turn(
            settings,
            chat_id,
            "Please summarize this.",
            InboundDocument(
                filename="plan.txt",
                file_key="plan",
                path=path,
                declared_bytes=path.stat().st_size,
            ),
        )
        fake_ollama.state.set_chat_script(
            ChatScript(replies=[{"content": "The deadline is 15 April."}])
        )
        return await chat(
            "what does section 3 say?", settings=settings, chat_id=chat_id
        )

    reply = asyncio.run(_run())
    combined = _combined_user_prompt(fake_ollama)
    excerpt = prompt_mod.excerpt_from_rendered_document(combined)
    assert excerpt is not None
    assert "15 April" in excerpt
    assert "15 April" in reply


def test_section_followup_flag_off_skips_document_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url, doc_followup=False)
    settings = load_settings()
    route = route_turn("what does section 3 say?")
    doc_view, _ = document_view_for_chat_turn(
        "what does section 3 say?",
        settings=settings,
        chat_id="no-such-thread",
        turn_route=route,
    )
    assert doc_view is None

    path = tmp_path / "doc.txt"
    path.write_text(
        "Part A: intro.\n\nPart B: context.\n\nPart C: deadline 15 April.",
        encoding="utf-8",
    )
    chat_id = "hea170-section-off"

    async def _run() -> None:
        fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
        await deliver_inbound_document_turn(
            settings,
            chat_id,
            "Please summarize this.",
            InboundDocument(
                filename="doc.txt",
                file_key="doc",
                path=path,
                declared_bytes=path.stat().st_size,
            ),
        )
        route2 = route_turn("what does section 3 say?")
        view, _ = document_view_for_chat_turn(
            "what does section 3 say?",
            settings=settings,
            chat_id=chat_id,
            turn_route=route2,
        )
        assert view is None

    asyncio.run(_run())


def test_prepare_document_view_respects_attach_already_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.document_memory import document_memory_store

    data_dir = tmp_path / "data"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data_dir))
    memory = document_memory_store(data_dir)
    chat_id = "verified-attach"
    memory.upsert_thread_document(
        chat_id,
        file_key="brief",
        filename="brief.txt",
        kind="text",
        segments=["The project owner is Sam."],
        chars_total=32,
        pages_total=1,
    )
    question = "what does section 3 say?"
    assert not prompt_mod.should_attach_stored_document(
        question,
        just_ingested=False,
        stored_segments=("The project owner is Sam.",),
        doc_followup_enabled=False,
    )
    view = prompt_mod.prepare_document_view(
        memory,
        chat_id,
        question,
        num_ctx=8192,
        just_ingested=False,
        attach_already_verified=True,
        doc_followup_enabled=True,
    )
    assert view is not None
    assert "Sam" in view.excerpt


def test_live3_docfollow_exact_answers_with_unhelpful_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _settings_env(monkeypatch, tmp_path, "http://127.0.0.1:1", doc_followup=True)
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    settings = load_settings()
    path = tmp_path / "field-notes.txt"
    path.write_text(
        "Field notes\nToken: sample-ref-blue\nDo not discard this note.\n",
        encoding="utf-8",
    )
    chat_id = "doc-followup"
    model_calls = []

    async def unhelpful_model(self, spec):
        assert not spec.tools.tool_names
        model_calls.append(spec)
        return SimpleNamespace(final_content="I could not find it.", error=None)

    monkeypatch.setattr(AgentRunner, "run", unhelpful_model)
    caption = "What is the Token value in this document? Reply with only the token string."
    last_line = "Quote the last line of that document exactly."

    async def run() -> tuple[str, str, str]:
        token = await deliver_inbound_document_turn(
            settings, chat_id, caption,
            InboundDocument(filename=path.name, file_key="notes", path=path),
        )
        filename = await chat(
            "Which file did I just send you? Give the file name.",
            settings=settings, chat_id=chat_id,
        )
        quote = await chat(last_line, settings=settings, chat_id=chat_id)
        return token, filename, quote

    token, filename, quote = asyncio.run(run())
    assert token == "sample-ref-blue"
    assert "field-notes.txt" in filename
    assert quote == "Do not discard this note."
    assert len(model_calls) == 1
    assert any("filename: field-notes.txt" in message["content"] for message in model_calls[0].initial_messages)

    tracing = get_tracing(settings)
    assert tracing is not None
    turns = tracing.store.recent_turns(limit=3)
    assert len(turns) == 3
    assert {turn["user_message"]: turn["final_reply"] for turn in turns} == {
        caption: token,
        "Which file did I just send you? Give the file name.": filename,
        last_line: quote,
    }
    assert all(not turn["tools_invoked"] for turn in turns)


@pytest.mark.parametrize(
    ("body", "caption", "max_chars", "expected"),
    [
        (
            "Notes\nPassword: placeholder",
            "Quote the last line of this file.",
            None,
            "Password=<REDACTED>",
        ),
        (
            "Token: first-value\nToken: second-value",
            "What is the token in this file? Reply with only the token.",
            None,
            "Please clarify.",
        ),
        (
            "Notes\nThis line is truncated.",
            "Quote the last line of this file.",
            12,
            "Please clarify.",
        ),
    ],
)
def test_exact_document_replies_respect_redaction_and_document_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    caption: str,
    max_chars: int | None,
    expected: str,
) -> None:
    _settings_env(monkeypatch, tmp_path, "http://127.0.0.1:1", doc_followup=True)
    if max_chars is not None:
        monkeypatch.setenv("HEARTH_DOCUMENT_MAX_STORED_CHARS", str(max_chars))
    settings = load_settings()
    path = tmp_path / "notes.txt"
    path.write_text(body, encoding="utf-8")

    async def model_fallback(self, spec):
        return SimpleNamespace(final_content="Please clarify.", error=None)

    monkeypatch.setattr(AgentRunner, "run", model_fallback)
    reply = asyncio.run(deliver_inbound_document_turn(
        settings, "doc-followup", caption,
        InboundDocument(filename=path.name, file_key="notes", path=path),
    ))
    assert reply.splitlines()[-1] == expected
