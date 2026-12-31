"""HEA-306 / HEA-58.3: mail logs and local turn traces contain metadata only."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb import app, tracing
from hearth_nb.mail import runtime as mail_runtime

_SENDER_NAME = "Fixture Sender"
_SENDER = f"{_SENDER_NAME} <fixture-sender@example.test>"
_SUBJECT = "Fixture invoice 306"
_MAIL_TURNS = (
    ("Which emails in my inbox are invoices?", "mail_list_recent", {}),  # "Summarize my inbox" is answered in code (HEA-625)
    ("Search my mail for invoice", "mail_search", {"subject": _SUBJECT}),
    ("Read the email with message_id 306", "mail_read", {"message_id": "306"}),
)


@pytest.fixture
def mailbox(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    sentinel = f"HEA306-SENTINEL-{uuid4().hex}"
    message = {
        "message_id": "306",
        "sender": _SENDER,
        "subject": _SUBJECT,
        "body": f"{sentinel} synthetic message body",
        "snippet": sentinel,
    }
    fixture_path = tmp_path / "mailbox.json"
    fixture_path.write_text(json.dumps([message]), encoding="utf-8")
    data_dir = tmp_path / "data"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data_dir))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(data_dir / "hearth.db"))
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(data_dir / "logs" / "egress.jsonl"))
    monkeypatch.setenv("HEARTH_TRACING", "1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(fixture_path))
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    monkeypatch.setattr(mail_runtime, "_TEST_BACKEND", None)
    caplog.set_level(logging.DEBUG, logger="hearth_nb")

    def no_real_mail(*args, **kwargs):
        pytest.fail("Mail subprocess must be simulated")

    monkeypatch.setattr(mail_runtime, "subprocess", SimpleNamespace(
        run=no_real_mail, TimeoutExpired=subprocess.TimeoutExpired,
    ))
    yield message, sentinel, data_dir
    trace_runtime = tracing._RUNTIMES.pop(str((data_dir / "traces.db").resolve()), None)
    if trace_runtime is not None:
        trace_runtime.store.close()


def _run_mail_turns(monkeypatch, check_result, *, reply_for, reader_words=None):
    async def run():
        for index, (prompt, tool, arguments) in enumerate(_MAIL_TURNS):
            reply = reply_for(tool)

            async def respond(_provider, *, messages, **kwargs):
                for message in messages:
                    if message.get("role") == "tool":
                        check_result(tool, message["content"])
                        return LLMResponse(content=reply)
                return LLMResponse(
                    content=None,
                    tool_calls=[ToolCallRequest(f"call-{index}", tool, arguments)],
                    finish_reason="tool_calls",
                )

            with monkeypatch.context() as model:
                model.setattr(app.HearthOllamaProvider, "chat_stream_with_retry", respond)
                said = await app.chat(prompt, chat_id=f"hea306-{index}")
                # When Mail can't be read, the reply is the reader's own words (HEA-625).
                assert reader_words in said if reader_words else said == reply

    asyncio.run(run())


def _assert_log_privacy(data_dir: Path, caplog, sentinel: str) -> None:
    # The local trace writer uses SQLite. The optional egress writer appends to
    # HEARTH_EGRESS_LOG. Read tools are local and need no connection in these turns.
    with closing(sqlite3.connect(data_dir / "traces.db")) as db:
        trace_dump = "\n".join(db.iterdump())
        spans = db.execute(
            "SELECT status, duration_ms, error, attrs FROM spans WHERE kind = 'tool'"
        ).fetchall()
    egress_log = data_dir / "logs" / "egress.jsonl"
    for sink, output in (
        ("caplog", caplog.text),
        ("traces.db", trace_dump),
        ("egress.jsonl", egress_log.read_text(encoding="utf-8") if egress_log.exists() else ""),
    ):
        for private_value in (sentinel, _SENDER_NAME, _SUBJECT):
            assert private_value not in output, f"private mail content in {sink}"
    assert len(spans) == len(_MAIL_TURNS)
    assert {json.loads(attrs)["tool"] for _, _, _, attrs in spans} == {
        tool for _, tool, _ in _MAIL_TURNS
    }
    for status, duration, error, attrs in spans:
        assert status == "ok"  # Mail permission failures are handled tool results.
        assert duration >= 0
        assert error is None
        assert set(json.loads(attrs)) == {"tool"}


@pytest.mark.parametrize("mode", ["fixture", "ok", "denied", "unavailable", "timeout"])
def test_mail_logs_contain_only_metadata(mailbox, mode, monkeypatch, caplog):
    message, sentinel, data_dir = mailbox
    if mode != "fixture":
        data_dir.mkdir(exist_ok=True)
        (data_dir / "connection-scopes.json").write_text(
            json.dumps({"email": {"account": "fixture-mail", "label": "Synthetic Mail", "path": ["Inbox"]}})
        )

        def simulate_osascript(args, **kwargs):
            assert args[0] == "osascript"
            if mode == "timeout":
                raise subprocess.TimeoutExpired(
                    args, kwargs["timeout"], output=sentinel, stderr=sentinel,
                )
            payload = {"error": sentinel} if mode == "unavailable" else {"messages": [message]}
            return subprocess.CompletedProcess(
                args,
                1 if mode == "denied" else 0,
                stdout=json.dumps(payload),
                stderr=f"-1743 {sentinel}" if mode == "denied" else "",
            )

        monkeypatch.setattr(mail_runtime, "sys", SimpleNamespace(platform="darwin"))
        monkeypatch.setattr(mail_runtime.subprocess, "run", simulate_osascript)
        monkeypatch.setattr(mail_runtime, "_TEST_BACKEND", mail_runtime.OsascriptMailBackend())

    def check_result(tool, result):
        if mode in {"fixture", "ok"}:
            assert _SUBJECT in result and _SENDER in result
            assert (sentinel in result) == (tool == "mail_read")
        elif mode == "denied":
            assert "Automation" in result
        else:
            assert "can't read Mail" in result

    def reply_for(tool):
        if mode not in {"fixture", "ok"}:
            return "Mail access failed."
        if tool == "mail_read":
            return f"The synthetic email says {sentinel}."
        return f"I found {_SUBJECT} from {_SENDER_NAME}."

    reader_words = None if mode in {"fixture", "ok"} else "Automation" if mode == "denied" else "can't read Mail"
    _run_mail_turns(monkeypatch, check_result, reply_for=reply_for, reader_words=reader_words)
    _assert_log_privacy(data_dir, caplog, sentinel)

    mail_lines = [
        record.getMessage()
        for record in caplog.records
        if record.name == mail_runtime.__name__
    ]
    if mode == "fixture":
        assert mail_lines == []
    else:
        count = 1 if mode == "ok" else 0
        assert len(mail_lines) == len(_MAIL_TURNS)
        for line, (_, tool, _) in zip(mail_lines, _MAIL_TURNS, strict=True):
            assert re.fullmatch(
                rf"mail tool={tool} status={mode} count={count} duration_ms=\d+", line
            )


def test_mail_answered_in_code_is_not_logged_either(mailbox, caplog):
    message, sentinel, data_dir = mailbox
    fixture = data_dir.parent / "mailbox.json"
    fixture.write_text(json.dumps([{**message, "date": "2026-06-14T10:00:00+00:00"}]), encoding="utf-8")
    for prompt in ("Read the email from Fixture Sender", "What did Fixture Sender send?"):
        said = asyncio.run(app.chat(prompt, chat_id="306", user_id="306"))
        assert _SUBJECT in said and sentinel in said
    with closing(sqlite3.connect(data_dir / "traces.db")) as db:
        sinks = [caplog.text, "\n".join(db.iterdump())]
    for path in (data_dir / "logs").glob("**/*"):
        if path.is_file():
            sinks.append(path.read_text(encoding="utf-8", errors="replace"))
    assert not any(private in sink for sink in sinks for private in (sentinel, _SUBJECT))
