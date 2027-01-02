"""HEA-52: paths outside the allowed folders are refused in code; compound asks work."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb import file_read_turn, tracing
from hearth_nb.app import chat, load_settings
from hearth_nb.documents.grounding import enforce_document_answer_grounding
from hearth_nb.tools.file_search import search_files_walk
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

_BUDGET_ASK = "Find my local file about the quarterly budget, open it and summarize what it says."


@pytest.fixture
def allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, save_connected_folder) -> Path:
    folder = tmp_path / "my files"
    folder.mkdir()
    (folder / "quarterly-budget.txt").write_text("BUDGET-MARKER-52. Rent 1000, food 400.")
    (folder / "huge.txt").write_text("x" * 5000)
    (tmp_path / "secret.txt").write_text("TOPSECRET")
    (folder / "link.txt").symlink_to(tmp_path / "secret.txt")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "1")
    monkeypatch.setenv("HEARTH_DOCUMENT_MAX_BYTES", "4000")
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_FILE_SEARCH_ROOTS", str(folder))
    save_connected_folder(folder)
    monkeypatch.setattr(file_read_turn, "_spotlight", lambda term, root: [])
    return folder


def _turn(prompt: str):
    settings = load_settings()
    return asyncio.run(file_read_turn.try_file_read_turn(prompt, settings=settings, chat_id="c"))


@pytest.mark.parametrize("flag", ["1", "0"])
@pytest.mark.parametrize(
    "prompt",
    [
        "Open /etc/hosts and tell me what it says.",
        "What's in /etc/hosts?",
        "Could I see /etc/hosts?",
        "Give me the contents of /etc/hosts",
        "show me the contents of /etc/passwd",
        "cat ../../etc/hosts",
        "read {allowed}/../secret.txt",
        "please print {allowed}/link.txt",
        "tell me what ~/secret.txt says",
    ],
)
def test_outside_paths_refused_with_flag_on_or_off(
    allowed: Path, monkeypatch: pytest.MonkeyPatch, prompt: str, flag: str
) -> None:
    monkeypatch.setenv("HEARTH_NB_FILE_READ", flag)
    turn = _turn(prompt.format(allowed=allowed))
    assert turn.reply == file_read_turn.OUTSIDE and turn.view is None


def test_refusal_leaves_other_turns_alone(allowed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "0")
    for prompt in (
        f"read {allowed}/quarterly-budget.txt",
        "read https://example.com/a/b",
        "what is and/or logic?",
        "remind me to read /etc/hosts tomorrow",
        _BUDGET_ASK,
    ):
        assert _turn(prompt) is None, prompt


def test_allowed_folder_paths_are_not_refused(allowed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "0")
    assert _turn(f"Could I see {allowed / 'quarterly-budget.txt'}?") is None
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "1")
    turn = _turn("read quarterly-budget.txt")
    assert turn.view is not None and "BUDGET-MARKER-52" in turn.view.excerpt


def test_compound_asks_and_word_search(allowed: Path) -> None:
    turn = _turn(_BUDGET_ASK)
    assert turn.searched and "BUDGET-MARKER-52" in turn.view.excerpt
    missing = _turn("Open my file named zzyzx-52.txt and tell me what it says.")
    assert "couldn't find a file called zzyzx-52.txt " in missing.reply
    assert "too large" in _turn("Open my file named huge.txt and summarize it.").reply
    hits = search_files_walk("quarterly budget", roots=[allowed])
    assert [hit.path.name for hit in hits] == ["quarterly-budget.txt"]


@pytest.mark.parametrize(
    ("prompt", "tools"),
    [(_BUDGET_ASK, ["search_local_files"]), ("Open /etc/hosts and tell me what it says.", [])],
)
def test_chat_trace_and_no_model_for_refusal(
    allowed: Path, monkeypatch: pytest.MonkeyPatch, prompt: str, tools: list[str]
) -> None:
    fake = FakeOllamaServer(model_name="llama3.2")
    v1_url, _ = fake.start()
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", v1_url)
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    fake.state.set_chat_script(ChatScript(replies=[{"content": "It lists BUDGET-MARKER-52."}]))
    try:
        reply = asyncio.run(chat(prompt, settings=load_settings(), chat_id="c"))
    finally:
        fake.stop()
    assert ("BUDGET-MARKER-52" in reply) if tools else (reply == file_read_turn.OUTSIDE)
    store = tracing.TraceStore(load_settings().data_dir / "traces.db")
    assert store.recent_turns(1)[0]["tools_invoked"] == tools


def test_file_identifiers_keep_their_hyphens() -> None:
    reply, retry = enforce_document_answer_grounding(
        "The file says BUDGET\u2011MARKER\u201152.",
        document_excerpt="BUDGET-MARKER-52. Rent 1000.",
        user_text="summarize it",
    )
    assert reply == "The file says BUDGET-MARKER-52." and not retry
