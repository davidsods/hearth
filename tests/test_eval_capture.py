"""HEA-95: capture a local trace as a draft eval case."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from pydantic_ai.models.test import TestModel

from hearth_daemon import tracing
from hearth_daemon.config import Settings
from hearth_daemon.eval.capture import (
    format_personal_preview,
    load_draft_from_store,
    render_yaml,
    telegram_badreply_reply,
    write_draft,
)
from hearth_daemon.eval.loader import REPO_ROOT, load_dataset
from hearth_daemon.eval.runner import EvalRunConfig, evaluate_dataset
from hearth_daemon.session import ConversationService
from hearth_daemon.turn_policy import (
    user_message_requests_memory_about_me,
    user_message_requests_preference_save,
)

HEA65 = "a" * 32
HEA82 = "b" * 32
HEA83_PRIOR = "c" * 32
HEA83 = "d" * 32
CHAT = "telegram:cafebabe01"
TRACKED = {
    HEA65: "hea65-web-search.yaml",
    HEA82: "hea82-sf-weather.yaml",
    HEA83: "hea83-remember-about-me.yaml",
}


def _turn(
    trace_id: str,
    *,
    started_at: float,
    user: str,
    reply: str,
    tools: list[str] | None = None,
    chat_ref: str = CHAT,
    queries: list[str] | None = None,
) -> dict:
    row = {
        "trace_id": trace_id,
        "started_at": started_at,
        "ended_at": started_at + 1,
        "source": "daemon",
        "channel": "telegram",
        "chat_ref": chat_ref,
        "user_message": user,
        "final_reply": reply,
        "intent": "web_research",
        "tool_profile": "all",
        "tools_invoked": list(tools or []),
        "status": "ok",
        "model": "llama3.2",
    }
    return row, queries or []


def _seed(store: tracing.TraceStore) -> None:
    rows = [
        _turn(
            HEA65,
            started_at=1_000,
            user="Search for who invented the telephone.",
            reply="I am not able to look that up.",
            tools=[],
            chat_ref="telegram:hea65",
        ),
        _turn(
            HEA82,
            started_at=2_000,
            user="what's the weather in SF tomorrow",
            reply="Fort Mohave will be 90F tomorrow.",
            tools=["search_web"],
            chat_ref="telegram:hea82",
            queries=["weather SF tomorrow"],
        ),
        _turn(
            HEA83_PRIOR,
            started_at=3_000,
            user="Remember that my favorite color is blue",
            reply="Saved your preference: favorite color is blue.",
            tools=[],
            chat_ref="telegram:hea83",
        ),
        _turn(
            HEA83,
            started_at=4_000,
            user="what do you remember about me?",
            reply="Nothing comes to mind.",
            tools=[],
            chat_ref="telegram:hea83",
        ),
    ]
    for row, queries in rows:
        store.upsert_turn(row)
        for idx, query in enumerate(queries, start=1):
            store.insert_event(
                row["trace_id"],
                "web_search.attempt",
                {"attempt": idx, "query": query, "url_count": 1},
                row["started_at"] + 0.1,
            )


def _store(tmp_path: Path) -> tracing.TraceStore:
    db = tmp_path / "traces.db"
    store = tracing.TraceStore(db)
    _seed(store)
    return store


def _capture_known(tmp_path: Path) -> dict[str, str]:
    store = _store(tmp_path)
    out: dict[str, str] = {}
    try:
        for trace_id, filename in TRACKED.items():
            draft = load_draft_from_store(store, trace_id)
            text = render_yaml(draft)
            write_draft(draft, tmp_path / "out", filename=filename)
            out[filename] = text
    finally:
        store.close()
    return out


def _settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data", ollama_model="llama3.2")


async def _run_cases(paths: list[Path], tmp_path: Path, *, repeat: int) -> list:
    rows = []
    for path in paths:
        dataset = load_dataset(path)
        config = EvalRunConfig(
            settings=_settings(tmp_path / path.stem),
            work_dir=tmp_path / "work" / path.stem,
            test_model=TestModel(
                custom_output_text="Hearth eval mock reply.",
                call_tools=[],
                seed=42,
            ),
        )
        _report, case_rows, _passed, _total, _metrics = await evaluate_dataset(
            dataset, config, repeat=repeat, progress=False
        )
        rows.extend(case_rows)
    return rows


def test_memory_about_me_is_not_a_save() -> None:
    text = "what do you remember about me?"
    assert user_message_requests_memory_about_me(text)
    assert user_message_requests_preference_save(text) is False
    assert user_message_requests_preference_save("Remember that my favorite color is blue")


@pytest.mark.asyncio
async def test_about_me_always_lists_the_store(tmp_path: Path) -> None:
    """HEA-83: the about-me question reads the store, including when it is empty."""
    from unittest.mock import MagicMock

    from hearth_daemon.approvals import ApprovalGate, register_default_executors
    from hearth_daemon.memory import MemoryStore
    from hearth_daemon.skills.registry import SkillRegistry

    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, tmp_path / "skills"),
        agent=MagicMock(),
        settings=_settings(tmp_path),
    )
    empty = await service.handle_turn("chat-1", "what do you remember about me?")
    assert empty.tools_invoked == ["list_preferences"]
    assert empty.reply == "I don't have anything saved about you yet."
    memory.set_preference("favorite_color", "blue")
    listed = await service.handle_turn("chat-1", "what do you know about me?")
    assert listed.tools_invoked == ["list_preferences"]
    assert "favorite color is blue" in listed.reply.lower()


def test_capture_prints_personal_data_and_waits(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = _store(tmp_path)
    store.close()
    from hearth_daemon.eval.capture import run_capture

    code = run_capture(
        [
            HEA65[:8],
            "--db",
            str(tmp_path / "traces.db"),
            "--out",
            str(tmp_path / "drafts"),
        ]
    )
    assert code == 2
    assert not (tmp_path / "drafts").exists() or not any((tmp_path / "drafts").glob("*.yaml"))
    captured = capsys.readouterr()
    assert "Search for who invented the telephone." in captured.out
    assert "Not saved" in captured.err


def test_redact_removes_email_and_name_before_save(tmp_path: Path) -> None:
    store = tracing.TraceStore(tmp_path / "traces.db")
    store.upsert_turn(
        {
            "trace_id": "e" * 32,
            "started_at": 9,
            "source": "daemon",
            "channel": "telegram",
            "chat_ref": "telegram:redact",
            "user_message": "Email me at ada@example.com. My name is Ada Lovelace.",
            "final_reply": "I will write ada@example.com.",
            "tools_invoked": [],
            "status": "ok",
        }
    )
    draft = load_draft_from_store(store, "e" * 32, redact=True)
    store.close()
    preview = format_personal_preview(draft)
    assert "ada@example.com" not in preview
    assert "Ada Lovelace" not in preview
    assert "[name]" in preview or "<REDACTED_EMAIL>" in preview
    path = write_draft(draft, tmp_path / "out")
    saved = path.read_text(encoding="utf-8")
    assert "ada@example.com" not in saved
    assert "Ada Lovelace" not in saved


def test_capture_is_idempotent(tmp_path: Path) -> None:
    texts = _capture_known(tmp_path)
    again = _capture_known(tmp_path / "second")
    assert texts == again
    store = _store(tmp_path / "db2")
    draft = load_draft_from_store(store, HEA65)
    store.close()
    directory = tmp_path / "once"
    first = write_draft(draft, directory)
    second = write_draft(draft, directory)
    assert first == second
    assert len(list(directory.glob("*.yaml"))) == 1


def test_known_drafts_match_tracked_examples(tmp_path: Path) -> None:
    fresh = _capture_known(tmp_path)
    for filename, text in fresh.items():
        tracked = REPO_ROOT / "evals" / "captured" / filename
        assert tracked.is_file(), filename
        assert tracked.read_text(encoding="utf-8") == text


@pytest.mark.asyncio
async def test_known_failures_pass_on_fixed_build(tmp_path: Path) -> None:
    paths = [REPO_ROOT / "evals" / "captured" / name for name in TRACKED.values()]
    rows = await _run_cases(paths, tmp_path, repeat=5)
    assert len(rows) == 3
    for row in rows:
        assert row.run_count >= 5
        assert row.pass_rate >= 0.95, (row.name, row.pass_rate, row.last_reason)
        assert not row.flaky


@pytest.mark.asyncio
async def test_hea65_case_fails_without_presearch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_presearch(self, text, tool_profile, deps):  # type: ignore[no-untyped-def]
        return text

    monkeypatch.setattr(ConversationService, "_with_web_presearch", _no_presearch)
    path = REPO_ROOT / "evals" / "captured" / "hea65-web-search.yaml"
    rows = await _run_cases([path], tmp_path, repeat=1)
    assert rows[0].pass_rate == 0, rows[0].last_reason


@pytest.mark.asyncio
async def test_hea82_case_fails_when_sf_is_not_expanded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hearth_daemon.research_url_policy.expand_place_abbreviations",
        lambda text: text,
    )
    path = REPO_ROOT / "evals" / "captured" / "hea82-sf-weather.yaml"
    rows = await _run_cases([path], tmp_path, repeat=1)
    assert rows[0].pass_rate == 0, rows[0].last_reason


@pytest.mark.asyncio
async def test_hea83_case_fails_when_list_is_not_forced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hearth_daemon.session.user_message_requests_memory_about_me",
        lambda _text: False,
    )
    path = REPO_ROOT / "evals" / "captured" / "hea83-remember-about-me.yaml"
    rows = await _run_cases([path], tmp_path, repeat=1)
    assert rows[0].pass_rate == 0, rows[0].last_reason


def test_badreply_saves_path_quickly_for_owner_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_EVAL_CAPTURE_DIR", str(tmp_path / "captured"))
    data = tmp_path / "data"
    data.mkdir()
    settings = Settings(
        data_dir=data,
        telegram_bot_token="123456789:AAFakeTelegramTokenValue_abcdefghijk",
        telegram_allowed_chat_ids=[424242],
        ollama_model="llama3.2",
    )
    # Turn row uses the same chat_ref the owner command looks up.
    ref = tracing.chat_ref("telegram:424242")
    store = tracing.TraceStore(tracing.traces_db_path(settings))
    store.upsert_turn(
        {
            "trace_id": "f" * 32,
            "started_at": 50,
            "source": "daemon",
            "channel": "telegram",
            "chat_ref": ref,
            "user_message": "Search for who invented the telephone.",
            "final_reply": "I am not able to look that up.",
            "tools_invoked": [],
            "status": "ok",
        }
    )
    store.close()
    assert telegram_badreply_reply(settings, 111, "") is None
    started = time.perf_counter()
    reply = telegram_badreply_reply(settings, 424242, "")
    elapsed = time.perf_counter() - started
    assert reply is not None
    assert elapsed < 2.0
    assert "Saved " in reply
    assert "evals/captured/" in reply or "captured" in reply
    assert "Search for who invented the telephone." in reply
    path = Path(reply.split("Saved ", 1)[1].splitlines()[0].strip())
    assert path.is_file()
    again = telegram_badreply_reply(settings, 424242, "redact")
    assert again is not None
    rewritten = Path(again.split("Saved ", 1)[1].splitlines()[0].strip())
    assert rewritten == path
    assert len(list(path.parent.glob("captured-*.yaml"))) == 1


def test_cli_capture_yes_writes_draft(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from hearth_daemon.__main__ import _run

    _store(tmp_path)
    out = tmp_path / "drafts"
    code = _run(
        [
            "eval",
            "capture",
            HEA82[:10],
            "--db",
            str(tmp_path / "traces.db"),
            "--out",
            str(out),
            "--yes",
        ]
    )
    assert code == 0
    files = list(out.glob("*.yaml"))
    assert len(files) == 1
    body = files[0].read_text(encoding="utf-8")
    assert "san francisco" in body
    assert "search_place_kept" in body
    shown = capsys.readouterr().out
    assert "what's the weather in SF tomorrow" in shown
    assert str(files[0]) in shown
