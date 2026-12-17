"""HEA-298 voice transcript and reply persistence with synthetic audio."""

import asyncio
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hearth_nb.app import HearthSettings
from hearth_nb.channels.telegram import build_telegram_channel, dispatch_inbound_once
from hearth_nb.voice.telegram_voice import VOICE_EMPTY_TRANSCRIPT_REPLY, VOICE_OVERSIZE_REPLY
from test_hea296_voice_privacy import CHAT_ID, VOICE_FIXTURES, _stub_local_commands

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/hea298-voice-rt-rows.py"
SESSION = f"hearth-nb:{CHAT_ID}"


# Same isolation as test_nb_voice_telegram.py: earlier tests may import nanobot.webui,
# which build_telegram_channel refuses.
from test_nb_voice_telegram import _clear_nanobot_webui_import  # noqa: E402,F401
MATH_TRANSCRIPT = "What is 2 + 2?"
MATH_REPLY = "2 + 2 = 4"


@pytest.mark.parametrize(
    ("fixture", "whisper_text", "duration", "stored_user", "reply"),
    [
        pytest.param("two_plus_two", MATH_TRANSCRIPT, 2, MATH_TRANSCRIPT, MATH_REPLY, id="two_plus_two"),
        pytest.param("silence", "", 2, "", VOICE_EMPTY_TRANSCRIPT_REPLY, id="silence"),
        pytest.param("noise", "[noise]", 2, "", VOICE_EMPTY_TRANSCRIPT_REPLY, id="noise"),
        pytest.param("two_plus_two", MATH_TRANSCRIPT, 121, "", VOICE_OVERSIZE_REPLY, id="oversize"),
    ],
)
def test_inbound_voice_stores_the_delivered_turn(
    tmp_path, monkeypatch, fixture, whisper_text, duration, stored_user, reply
):
    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:1/v1",
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
        intent_router_mode="deterministic",
        tracing_enabled=False,
        telegram_allowed_chat_ids=(CHAT_ID,),
        thread_history_enabled=True,
    )
    monkeypatch.setenv("HEARTH_NB_EVERYDAY_ENABLED", "1")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    token = "123456789:AAFakeTelegramTokenValue_abcdefghijk"
    channel = build_telegram_channel(settings, token)
    calls: list[str] = []
    _stub_local_commands(monkeypatch, tmp_path, transcript=whisper_text, calls=calls)
    audio = (VOICE_FIXTURES / f"{fixture}.ogg").read_bytes()

    async def download(*, custom_path: str) -> None:
        Path(custom_path).write_bytes(audio)

    tg_file = SimpleNamespace(download_to_drive=AsyncMock(side_effect=download))
    channel._app = SimpleNamespace(bot=SimpleNamespace(get_file=AsyncMock(return_value=tg_file)))
    channel.send = AsyncMock()
    message = SimpleNamespace(message_id=1, chat=SimpleNamespace(type="private"))
    voice = SimpleNamespace(file_id="synthetic-voice", duration=duration, file_size=len(audio))

    async def roundtrip() -> None:
        await channel._process_inbound_voice(message, CHAT_ID, voice)
        assert await dispatch_inbound_once(channel, settings, token) == (reply == MATH_REPLY)

    asyncio.run(roundtrip())

    channel.send.assert_awaited_once()
    assert channel.send.call_args.args[0].content == reply
    db = settings.data_dir / "nb" / "hearth.db"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            "SELECT record FROM messages WHERE session_key = ? ORDER BY position", (SESSION,)
        ).fetchall()
    records = [json.loads(record) for (record,) in rows]
    assert [(record["role"], record["content"]) for record in records] == [
        ("user", stored_user), ("assistant", reply),
    ]
    assert calls == ([] if reply == VOICE_OVERSIZE_REPLY else ["ffmpeg", "whisper"])
    assert list((settings.data_dir / "inbound-tmp").iterdir()) == []


def _seed(db, messages, *, session=SESSION, timestamp="2026-12-16T12:00:00"):
    db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS messages (session_key TEXT, position INTEGER, record TEXT, "
            "PRIMARY KEY (session_key, position))"
        )
        conn.executemany(
            "INSERT OR REPLACE INTO messages VALUES (?, ?, ?)",
            [
                (
                    session,
                    idx,
                    json.dumps(
                        {"role": role, "content": content, "timestamp": timestamp}
                    ),
                )
                for idx, (role, content) in enumerate(messages)
            ],
        )


def _seed_append(db, messages, *, session=SESSION):
    with closing(sqlite3.connect(db)) as conn, conn:
        start = conn.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM messages WHERE session_key = ?", (session,)).fetchone()[0]
        conn.executemany(
            "INSERT INTO messages VALUES (?, ?, ?)",
            [
                (session, start + idx, json.dumps({"role": role, "content": content, "timestamp": "2026-12-16T12:00:00"}))
                for idx, (role, content) in enumerate(messages)
            ],
        )


def _report(path, case, reply, *, ok=True, passed=True):
    suite = "voice-" + case.replace("_", "-")
    path.write_text(json.dumps({"suite": suite, "passed": passed, "cases": [{"name": suite, "ok": ok, "attempts": [{"ok": ok, "reply_excerpt": reply}]}]}))
    return path


def _run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True)


def test_cli_checks_latest_pair_for_the_selected_chat(tmp_path):
    db = tmp_path / "lane #1" / "nb" / "hearth.db"
    math_pair = [("user", "What's two plus two?"), ("assistant", MATH_REPLY)]
    _seed(db, [("user", "old transcript"), ("assistant", "old reply")], timestamp="2026-12-15T12:00:00")
    _seed_append(db, math_pair)
    _seed(db, [("user", "unrelated transcript"), ("assistant", "unrelated reply")], session="hearth-nb:2")
    args = ("--case", "two_plus_two", "--db", db)

    ambiguous = _run(*args)
    assert ambiguous.returncode == 1 and "specify --chat-id" in ambiguous.stdout
    good = _run(*args, "--chat-id", CHAT_ID, "--since", "2026-12-16T00:00:00+00:00")
    assert good.returncode == 0 and good.stdout.startswith("PASS two_plus_two")
    assert "unrelated" not in good.stdout and "old transcript" not in good.stdout

    leftover = db.parent.parent / "inbound-tmp" / "voice.ogg"
    leftover.parent.mkdir()
    leftover.touch()
    failed = _run(*args, "--chat-id", CHAT_ID, "--since", "2026-12-16T00:00:00+00:00")
    assert failed.returncode == 1 and "1 audio file(s) remain" in failed.stdout
    leftover.unlink()

    _seed(db, [*math_pair, ("user", "new transcript without a reply")])
    failed = _run(*args, "--chat-id", CHAT_ID, "--since", "2026-12-16T00:00:00+00:00")
    assert failed.returncode == 1 and failed.stdout.startswith("FAIL two_plus_two")


def test_cli_fails_if_db_is_missing_without_creating_it(tmp_path):
    db = tmp_path / "missing.db"
    result = _run("--db", db, "--case", "noise")
    assert result.returncode == 1 and result.stdout.startswith("FAIL noise")
    assert not db.exists()


def test_cli_combines_three_lanes_and_detects_leftover_audio(tmp_path):
    args = []
    for case, user, assistant in (
        ("two_plus_two", "What's 2 plus 2?", MATH_REPLY),
        ("silence", "", VOICE_EMPTY_TRANSCRIPT_REPLY),
        ("noise", "", VOICE_EMPTY_TRANSCRIPT_REPLY),
    ):
        db = tmp_path / case / "nb" / "hearth.db"
        _seed(db, [("user", user), ("assistant", assistant)])
        args.extend(("--check", f"{case}={db}:{tmp_path / case}-data"))
        reply = MATH_REPLY if case == "two_plus_two" else VOICE_EMPTY_TRANSCRIPT_REPLY
        args.extend(("--report-check", f"{case}={_report(tmp_path / f'{case}-report.json', case, reply)}"))

    good = _run(*args, "--since", "2000-01-01T00:00:00+00:00")
    assert good.returncode == 0 and good.stdout.count("PASS ") == 3

    leftover = tmp_path / "noise-data" / "inbound-tmp" / "download" / "voice.WAV"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"synthetic audio")
    failed = _run(*args, "--since", "2000-01-01T00:00:00+00:00")
    assert failed.returncode == 1 and failed.stdout.count("PASS ") == 2
    assert "FAIL noise" in failed.stdout and "1 audio file(s) remain" in failed.stdout

    leftover.unlink()
    _seed(tmp_path / "noise" / "nb" / "hearth.db", [("user", ""), ("assistant", "Wrong reply")])
    failed = _run(*args, "--since", "2000-01-01T00:00:00+00:00")
    assert failed.returncode == 1 and "does not match the no-speech reply" in failed.stdout


def test_cli_rejects_wrong_answer_nonempty_no_speech_user_and_stale_rows(tmp_path):
    db = tmp_path / "lane" / "nb" / "hearth.db"
    _seed(db, [("user", "What's 2 plus 2?"), ("assistant", "The answer is five")])
    wrong = _run("--case", "two_plus_two", "--db", db)
    assert wrong.returncode == 1 and "four" in wrong.stdout

    _seed(db, [("user", "unrelated text"), ("assistant", VOICE_EMPTY_TRANSCRIPT_REPLY)])
    nonempty = _run("--case", "silence", "--db", db)
    assert nonempty.returncode == 1 and "not empty" in nonempty.stdout

    _seed(db, [("user", ""), ("assistant", VOICE_EMPTY_TRANSCRIPT_REPLY)])
    assert _run("--case", "noise", "--db", db).returncode == 0
    stale = _run("--case", "noise", "--db", db, "--since", "2999-01-01T00:00:00+00:00")
    assert stale.returncode == 1 and "found 0" in stale.stdout
    fresh = _run("--case", "noise", "--db", db, "--since", "2000-01-01T00:00:00+00:00")
    assert fresh.returncode == 0


def test_history_write_failure_sends_one_reply_and_cleans_up(tmp_path, monkeypatch):
    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:1/v1",
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
        tracing_enabled=False,
        telegram_allowed_chat_ids=(CHAT_ID,),
        thread_history_enabled=True,
    )
    channel = build_telegram_channel(settings, "123456789:AAFakeTelegramTokenValue_abcdefghijk")
    _stub_local_commands(monkeypatch, tmp_path, transcript="")
    audio = (VOICE_FIXTURES / "silence.ogg").read_bytes()

    async def download(*, custom_path: str) -> None:
        Path(custom_path).write_bytes(audio)

    tg_file = SimpleNamespace(download_to_drive=AsyncMock(side_effect=download))
    channel._app = SimpleNamespace(bot=SimpleNamespace(get_file=AsyncMock(return_value=tg_file)))
    channel.send = AsyncMock()

    def boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("synthetic history write failure")

    monkeypatch.setattr("hearth_nb.channels.telegram.remember_channel_turn", boom)
    message = SimpleNamespace(message_id=1, chat=SimpleNamespace(type="private"))
    voice = SimpleNamespace(file_id="synthetic-voice", duration=2, file_size=len(audio))
    asyncio.run(channel._process_inbound_voice(message, CHAT_ID, voice))

    channel.send.assert_awaited_once()
    assert channel.send.call_args.args[0].content == VOICE_EMPTY_TRANSCRIPT_REPLY
    assert list((settings.data_dir / "inbound-tmp").iterdir()) == []


def test_cli_combined_requires_since_and_distinct_databases(tmp_path):
    args = []
    for case, user in (("two_plus_two", "What's 2 plus 2?"), ("silence", ""), ("noise", "")):
        db = tmp_path / case / "nb" / "hearth.db"
        reply = MATH_REPLY if case == "two_plus_two" else VOICE_EMPTY_TRANSCRIPT_REPLY
        _seed(db, [("user", user), ("assistant", reply)])
        args.extend(("--check", f"{case}={db}"))
        reply = MATH_REPLY if case == "two_plus_two" else VOICE_EMPTY_TRANSCRIPT_REPLY
        args.extend(("--report-check", f"{case}={_report(tmp_path / f'{case}-report.json', case, reply)}"))
    missing_since = _run(*args)
    assert missing_since.returncode == 2 and "requires --since" in missing_since.stderr
    ok = _run(*args, "--since", "2000-01-01T00:00:00+00:00")
    assert ok.returncode == 0 and ok.stdout.count("PASS ") == 3
    same = tmp_path / "two_plus_two" / "nb" / "hearth.db"
    dup = _run("--check", f"two_plus_two={same}", "--check", f"silence={same}", "--check", f"noise={same}",
               "--since", "2000-01-01T00:00:00+00:00")
    assert dup.returncode == 2 and "different lane database" in dup.stderr


def test_cli_compares_stored_reply_with_observed_round_trip_reply(tmp_path):
    db = tmp_path / "lane" / "nb" / "hearth.db"
    _seed(db, [("user", "What's 2 plus 2?"), ("assistant", "It is 5, not 4.")])
    mismatch = _run("--case", "two_plus_two", "--db", db, "--reply", "2 + 2 = 4")
    assert mismatch.returncode == 1 and "differs from the reply" in mismatch.stdout
    _seed(db, [("user", "What's 2 plus 2?"), ("assistant", MATH_REPLY)])
    report = _report(tmp_path / "report.json", "two_plus_two", MATH_REPLY)
    good = _run("--case", "two_plus_two", "--db", db, "--report", report)
    assert good.returncode == 0 and good.stdout.startswith("PASS two_plus_two")


def test_cli_rejects_duplicate_pair_failed_attempt_and_wrong_case_report(tmp_path):
    db = tmp_path / "lane" / "nb" / "hearth.db"
    pair = [("user", ""), ("assistant", VOICE_EMPTY_TRANSCRIPT_REPLY)]
    _seed(db, pair + pair)
    dup = _run("--case", "silence", "--db", db, "--since", "2000-01-01T00:00:00+00:00")
    assert dup.returncode == 1 and "found 4" in dup.stdout

    _seed(db, pair)
    failed_report = _report(tmp_path / "failed.json", "silence", VOICE_EMPTY_TRANSCRIPT_REPLY, ok=False, passed=False)
    bad = _run("--case", "silence", "--db", db, "--report", failed_report)
    assert bad.returncode == 2 and "did not pass" in bad.stderr
    other = _report(tmp_path / "other.json", "noise", VOICE_EMPTY_TRANSCRIPT_REPLY)
    wrong_case = _run("--case", "silence", "--db", db, "--report", other)
    assert wrong_case.returncode == 2 and "not voice-silence" in wrong_case.stderr
