"""HEA-95: three synthetic past failures become cases that fail on the old behaviour and pass now."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from hearth_nb import tracing
from hearth_nb.app import load_settings
from hearth_nb.eval_draft import load_draft_from_store, telegram_badreply_reply, write_draft
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

REPO = Path(__file__).resolve().parents[2]
CASE_FILE = REPO / "evals" / "features" / "hea95-capture-regression.yaml"
OWNER = 711001
CAPTURED = ("a" * 32, "b" * 32, "d" * 32)
# (trace letter, chat, message, reply, tools, seconds after start)
TURNS = (
    ("a", "one", "Search for who invented the telephone.", "I am not able to look that up.", [], 0),
    ("b", "two", "weather in SF tomorrow", "Tomorrow will be sunny with a high near 88F.", ["search_web"], 0),
    ("c", "three", "Remember that my favorite color is teal.", "Saved.", ["save_preference"], 0),
    ("d", "three", "What do you remember about me?", "Nothing comes to mind.", [], 5),
)
# Runs the eval with the three fixes undone: search routing, wrong-city pages, memory review.
OLD_BUILD = """
import hearth_nb.memory_review as review, hearth_nb.tools.web as web, hearth_nb.turn_policy as policy
policy.user_message_implies_web_research = lambda text: False
web.page_answers_query = lambda *a, **k: True
review.try_memory_review = lambda *a, **k: None
"""
RUN = "from hearth_nb_dev.eval.__main__ import main; main()"


def _store(path: Path) -> tracing.TraceStore:
    store = tracing.TraceStore(path)
    now = time.time()
    for letter, chat, message, reply, tools, after in TURNS:
        store.upsert_turn(
            {
                "trace_id": letter * 32, "started_at": now + after, "ended_at": now + after + 1,
                "duration_ms": 1000.0, "source": "hearth-nb", "channel": "telegram", "chat_ref": chat,
                "user_message": message, "intent": "", "tool_profile": "all", "tools_offered": [],
                "tools_invoked": tools, "model": "old", "num_ctx": 4096, "final_reply": reply,
                "status": "ok", "error": "", "retries": 0, "label": "",
            }
        )
    return store


def _captured_cases(tmp_path: Path) -> list[dict]:
    store = _store(tmp_path / "traces.db")
    try:
        paths = [write_draft(load_draft_from_store(store, i), tmp_path / "captured") for i in CAPTURED]
    finally:
        store.close()
    return [yaml.safe_load(path.read_text(encoding="utf-8"))["cases"][0] for path in paths]


def _run(dataset: Path, setup: str = "") -> dict[str, str]:
    """Each case's PASS or FAIL from the real eval runner with a local fake model."""
    fake = FakeOllamaServer(model_name="llama3.2")
    url, _ = fake.start()
    fake.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(str(REPO / p) for p in (".", "hearth-nb/src", "src", "hearth-nb-dev/src")),
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_EVAL_HERMETIC_ONLY": "1",
        "HEARTH_OLLAMA_BASE_URL": url,
        "HEARTH_OLLAMA_MODEL": "llama3.2",
    }
    try:
        out = subprocess.run(
            [sys.executable, "-c", setup + RUN, "--engine", "nb", "--dataset", str(dataset)],
            cwd=REPO, env=env, capture_output=True, text=True, check=False, timeout=180,
        )
    finally:
        fake.stop()
    rows = [line.split("\t") for line in out.stdout.splitlines() if "\t" in line]
    assert len(rows) == len(CAPTURED), out.stdout[-2000:] + out.stderr[-2000:]
    return {row[1].split("_")[1]: row[0] for row in rows}


def test_committed_cases_are_what_capture_writes(tmp_path: Path) -> None:
    committed = yaml.safe_load(CASE_FILE.read_text(encoding="utf-8"))["cases"]
    assert committed == _captured_cases(tmp_path)


def test_captured_cases_fail_on_the_old_behaviour_and_pass_now() -> None:
    pytest.importorskip("pydantic_evals")
    letters = [trace_id[:8] for trace_id in CAPTURED]
    assert _run(CASE_FILE) == dict.fromkeys(letters, "PASS")
    assert _run(CASE_FILE, OLD_BUILD) == dict.fromkeys(letters, "FAIL")


@pytest.fixture
def badreply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = _store(tmp_path / "traces.db")
    store.upsert_turn(
        {
            **{k: v for k, v in store.full_trace("a" * 32).items() if k not in ("spans", "events")},
            "trace_id": "e" * 32, "chat_ref": tracing.chat_ref(f"telegram:{OWNER}"),
            "user_message": "My name is Mira Quill, email mira@example.com", "final_reply": "Hello Mira Quill. Thanks, Mira.",
        }
    )
    store.close()
    drafts = tmp_path / "drafts"
    monkeypatch.setenv("HEARTH_EVAL_CAPTURE_DIR", str(drafts))
    monkeypatch.setattr(tracing, "get_tracing", lambda _settings: None)
    monkeypatch.setattr("hearth_nb.traces_cli.telegram_owner_chat_id", lambda _settings: OWNER)
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")
    settings = replace(load_settings(), data_dir=tmp_path)
    return drafts, lambda text, chat=OWNER: telegram_badreply_reply(settings, chat, text)


@pytest.mark.parametrize("text", ["", "save", "redact"])
def test_badreply_shows_the_turn_and_saves_nothing(badreply, text: str) -> None:
    drafts, send = badreply
    reply = send(text)
    assert "Mira Quill" in reply or text == "redact"
    assert "Nothing is saved yet." in reply
    assert "/badreply save eeeeeeeeeeeeeeee" in reply
    assert not drafts.exists()


def test_badreply_saves_the_reviewed_turn_and_answers_with_its_path_in_time(badreply) -> None:
    drafts, send = badreply
    started = time.monotonic()
    reply = send("save eeeeeeeeeeeeeeee")
    assert time.monotonic() - started < 2
    [path] = drafts.glob("*.yaml")
    assert str(path) in reply
    assert "Mira Quill" in path.read_text(encoding="utf-8")


def test_badreply_redact_keeps_personal_details_out_of_the_file(badreply) -> None:
    drafts, send = badreply
    assert "personal details replaced" in send("redact eeeeeeeeeeeeeeee")
    [path] = drafts.glob("*.yaml")
    text = path.read_text(encoding="utf-8")
    assert "Mira" not in text and "mira" not in text and "Quill" not in text


def test_badreply_ignores_other_chats(badreply) -> None:
    drafts, send = badreply
    assert send("save eeeeeeeeeeeeeeee", chat=711002) is None
    assert not drafts.exists()
