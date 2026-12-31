"""HEA-99: draft replies into Mail.app Drafts, never transmitting."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from hearth_nb.flags import flag_env_value
from hearth_nb.mail import drafts
from hearth_nb.mail.draft_jxa import SAVE_DRAFT_JXA, assert_draft_jxa_never_transmits
from hearth_nb.mail.runtime import (
    FakeMailBackend,
    MailMessageRow,
    reset_mail_backend_for_tests,
    set_mail_backend_for_tests,
)

_REPO = Path(__file__).resolve().parents[2]
_CASES = yaml.safe_load(
    (_REPO / "evals/features/hea99-mail-draft.yaml").read_text(encoding="utf-8")
)["cases"]
_FLAG = "HEARTH_NB_MAIL_DRAFT_ENABLED"


def _row(item: dict) -> MailMessageRow:
    return MailMessageRow(item["message_id"], item["sender"], item["subject"], item["date"])


def _mailbox(**kwargs) -> FakeMailBackend:
    fake = FakeMailBackend(tuple(_row(m) for m in _CASES[0]["metadata"]["mail_eval_messages"]), **kwargs)
    set_mail_backend_for_tests(fake)
    return fake


@pytest.fixture(autouse=True)
def _no_real_mail():
    yield
    reset_mail_backend_for_tests()


def _turn(tmp_path: Path, text: str, chat: str = "c") -> str | None:
    return drafts.handle_draft_turn(text, chat_id=chat, data_dir=tmp_path)


def test_flag_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_FLAG, raising=False)
    assert flag_env_value(_FLAG) is False


def test_there_are_15_eval_cases() -> None:
    assert len(_CASES) == 15


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_case_picks_thread_and_saves_one_draft(case: dict, tmp_path: Path) -> None:
    meta = case["metadata"]
    for _ in range(5):
        fake = _mailbox()
        reply = _turn(tmp_path, case["inputs"]["prompt"])
        assert "has not been sent" in reply
        assert len(fake.drafts) == 1
        message_id, body = next(iter(fake.drafts.values()))
        assert message_id == meta["expect_message_id"]
        assert body.endswith(meta["expect_body"])
        assert body in reply


def test_edit_and_retry_keep_one_draft(tmp_path: Path) -> None:
    fake = _mailbox()
    _turn(tmp_path, "reply to Sam saying Thursday works")
    _turn(tmp_path, "reply to Sam saying Thursday works")
    assert "Updated the draft" in _turn(tmp_path, "change it to Friday works")
    assert "Updated the draft" in _turn(tmp_path, "change the draft to say Monday works")
    assert list(fake.drafts.values()) == [("1", "Hi Sam,\n\nMonday works.")]


def test_change_it_only_right_after_a_draft_turn(tmp_path: Path) -> None:
    fake = _mailbox()
    assert _turn(tmp_path, "change it to 3pm") is None
    _turn(tmp_path, "reply to Sam saying yes")
    assert _turn(tmp_path, "change it to 3pm", chat="other") is None
    assert _turn(tmp_path, "what's the weather") is None
    assert _turn(tmp_path, "change it to 3pm") is None
    assert list(fake.drafts.values()) == [("1", "Hi Sam,\n\nYes.")]


@pytest.mark.parametrize(
    "text",
    ["Reply with exactly: ok", "reply to me with a joke", "summarize my inbox", "text Sam that hi"],
)
def test_other_phrasings_fall_through(text: str, tmp_path: Path) -> None:
    _mailbox()
    assert _turn(tmp_path, text) is None


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("reply to Jordan saying hi", "couldn't find"),
        ("reply to Sam about taxes saying hi", "couldn't find"),
        ("reply to them saying hi", "Who should I reply to"),
        ("reply to Sam saying " + "x" * 2001, "too long"),
    ],
)
def test_failures_are_plain_and_save_nothing(text: str, needle: str, tmp_path: Path) -> None:
    fake = _mailbox()
    assert needle in _turn(tmp_path, text)
    assert not fake.drafts


def test_two_people_with_one_name_asks(tmp_path: Path) -> None:
    fake = FakeMailBackend(
        (
            MailMessageRow("1", "Sam Chen <sam@a.example>", "A", ""),
            MailMessageRow("2", "Sam Ode <sam@b.example>", "B", ""),
        )
    )
    set_mail_backend_for_tests(fake)
    assert "More than one sender" in _turn(tmp_path, "reply to Sam saying hi")
    assert not fake.drafts


def test_permission_denied(tmp_path: Path) -> None:
    fake = _mailbox(permission="denied")
    assert "Automation" in _turn(tmp_path, "reply to Sam saying hi")
    assert not fake.drafts


def test_lost_draft_is_not_duplicated(tmp_path: Path) -> None:
    fake = _mailbox()
    _turn(tmp_path, "reply to Sam saying hi")
    fake.drafts.clear()  # Mail restarted: the open draft can no longer be edited
    assert "didn't make a second copy" in _turn(tmp_path, "change it to bye")
    assert not fake.drafts


def _fake_osascript(monkeypatch: pytest.MonkeyPatch, *, timeout_on_save: bool = False) -> list:
    calls: list = []
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")

    def run(argv, **kwargs):
        assert argv[:4] == ["osascript", "-l", "JavaScript", "-e"]
        script, payload = argv[4], json.loads(argv[5])
        calls.append((script, payload))
        if script == SAVE_DRAFT_JXA:
            if timeout_on_save and payload["draft_id"] is None:
                raise subprocess.TimeoutExpired(argv, 45)
            if payload["draft_id"] == "":
                out = {"error": "draft_gone"}
            else:
                out = {"draft_id": "77"}
        else:
            out = {"messages": [{"message_id": "9", "sender": "Sam <s@x.example>", "subject": "Hi"}]}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(out), stderr="")

    monkeypatch.setattr(drafts.sys, "platform", "darwin")
    monkeypatch.setattr(drafts.subprocess, "run", run)
    reset_mail_backend_for_tests()
    return calls


def test_no_code_path_transmits(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = _fake_osascript(monkeypatch)
    _turn(tmp_path, "reply to Sam saying please send it")
    _turn(tmp_path, "change it to send it now")
    assert [p["draft_id"] for s, p in calls if s == SAVE_DRAFT_JXA] == [None, "77"]
    assert_draft_jxa_never_transmits()
    for script, _ in calls:
        assert ".send(" not in script and "Mail.send" not in script
    source = Path(drafts.__file__).read_text(encoding="utf-8")
    assert "hearth_nb.send" not in source and ".send(" not in source


def test_timeout_never_claims_success_or_creates_twice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _fake_osascript(monkeypatch, timeout_on_save=True)
    assert "can't confirm" in _turn(tmp_path, "reply to Sam saying hi")
    assert "didn't make a second copy" in _turn(tmp_path, "reply to Sam saying hi")
    assert [p["draft_id"] for s, p in calls if s == SAVE_DRAFT_JXA] == [None, ""]


@pytest.mark.parametrize("enabled", [True, False])
def test_chat_wiring_follows_flag(
    enabled: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb import app

    seen: list[str] = []

    def handle(text: str, **_: object) -> str:
        seen.append(text)
        return "drafted"

    class _Stop(Exception):
        pass

    def stop(*_: object, **__: object) -> None:
        raise _Stop

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    # Discard port: nothing listens, and neither branch reaches the model.
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
    monkeypatch.setenv(_FLAG, "1" if enabled else "0")
    monkeypatch.setattr(drafts, "handle_draft_turn", handle)
    # The first step after the draft hook; stops the flag-off turn before any model call.
    monkeypatch.setattr("hearth_nb.url_prefetch.url_prefetch_enabled", stop)
    text = "reply to Sam saying hi"
    if enabled:
        assert asyncio.run(app.chat(text)) == "drafted"
        assert seen == [text]
    else:
        with pytest.raises(_Stop):
            asyncio.run(app.chat(text))
        assert not seen
