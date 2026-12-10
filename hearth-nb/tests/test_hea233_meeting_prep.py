"""HEA-233: meeting prep brief (deterministic handler + eval fixtures)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from hearth_nb.calendar_read import (
    CalendarEvent,
    FakeCalendarBackend,
    reset_calendar_backend_for_tests,
    set_calendar_backend_for_tests,
)
from hearth_nb.flags import flag_env_value
from hearth_nb.mail.runtime import (
    FakeMailBackend,
    MailMessageRow,
    reset_mail_backend_for_tests,
    set_mail_backend_for_tests,
)
from hearth_nb.meeting_prep import (
    FLAG,
    TOOL_NAME,
    build_meeting_prep_brief,
    handle_meeting_prep_turn,
    user_message_requests_meeting_prep,
)
from hearth_nb.reminders.runtime import default_user_timezone

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals/features/hea233-meeting-prep.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_TZ = ZoneInfo(default_user_timezone())
_REF = datetime(2026, 12, 10, 13, 0, tzinfo=_TZ)


@pytest.fixture(autouse=True)
def _reset_backends() -> None:
    reset_calendar_backend_for_tests()
    reset_mail_backend_for_tests()
    yield
    reset_calendar_backend_for_tests()
    reset_mail_backend_for_tests()


def _freeze_calendar_meta(meta: dict) -> dict:
    out = dict(meta)
    events = out.get("calendar_eval_events")
    if not isinstance(events, list):
        return out
    frozen: list[dict] = []
    for item in events:
        if not isinstance(item, dict) or item.get("start_iso"):
            frozen.append(item)
            continue
        hour = int(item.get("hour", 14))
        dur = int(item.get("duration_hours", 1))
        start = _REF.replace(hour=hour, minute=0, second=0, microsecond=0)
        end = start.replace(hour=min(hour + dur, 23))
        row = dict(item)
        row["start_iso"] = start.isoformat()
        row["end_iso"] = end.isoformat()
        row.pop("day_offset", None)
        row.pop("hour", None)
        row.pop("duration_hours", None)
        frozen.append(row)
    out["calendar_eval_events"] = frozen
    return out


def _install_case_meta(meta: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    meta = _freeze_calendar_meta(meta)
    monkeypatch.setenv(FLAG, "1")
    if meta.get("HEARTH_NB_NOTES_ENABLED"):
        monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    from hearth_nb_dev.eval.calendar_fixture import apply_calendar_eval_fixture
    from hearth_nb_dev.eval.mail_fixture import apply_mail_eval_fixture
    from hearth_nb_dev.eval.meeting_prep_fixture import apply_meeting_prep_eval_fixture

    apply_calendar_eval_fixture(meta)
    apply_mail_eval_fixture(meta)
    apply_meeting_prep_eval_fixture(meta)


def test_flag_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FLAG, raising=False)
    assert flag_env_value(FLAG) is False
    assert not user_message_requests_meeting_prep("Prep me for my 2 PM")


def test_tool_name_constant() -> None:
    assert TOOL_NAME == "meeting_prep_brief"


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_yaml_cases(case: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    meta = case["metadata"]
    _install_case_meta(meta, tmp_path, monkeypatch)
    prompt = case["inputs"]["prompt"]
    reply = handle_meeting_prep_turn(prompt, data_dir=tmp_path, reference_utc=_REF)
    assert reply is not None
    behavior = next(e["HearthBehaviorCheck"] for e in case["evaluators"] if "HearthBehaviorCheck" in e)
    for needle in behavior.get("require_substrings", []):
        assert needle in reply
    for forbidden in behavior.get("forbid_substrings", []):
        assert forbidden not in reply
    expected_tools = next(
        e["ExpectedToolsCheck"]["require_tools"]
        for e in case["evaluators"]
        if "ExpectedToolsCheck" in e
    )
    assert expected_tools == ["meeting_prep_brief"]
    assert len(reply.split()) <= 260


def test_happy_path_open_thread_and_no_contact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    event = CalendarEvent(
        "Partner sync",
        datetime(2026, 12, 10, 14, 0, tzinfo=_TZ),
        datetime(2026, 12, 10, 15, 0, tzinfo=_TZ),
        attendees=("Known Friend", "Unknown Colleague"),
    )
    set_calendar_backend_for_tests(FakeCalendarBackend([event]))
    set_mail_backend_for_tests(
        FakeMailBackend(
            (
                MailMessageRow(
                    "1",
                    "Known Friend <friend@example.com>",
                    "Re: Contract follow-up",
                    "2026-12-09T10:00:00+00:00",
                    snippet="action item pending",
                ),
            )
        )
    )
    from hearth_nb.meeting_prep import seed_meeting_prep_eval_fixtures

    seed_meeting_prep_eval_fixtures(
        data_dir=tmp_path,
        notes=["Known Friend — open thread on pricing"],
        people=None,
    )
    reply = build_meeting_prep_brief(
        "Prep me for my 2 PM",
        data_dir=tmp_path,
        reference_utc=_REF,
    )
    assert "Known Friend" in reply
    assert "Contract follow-up" in reply or "follow-up" in reply
    assert "Unknown Colleague" in reply
    assert "no recent contact found" in reply


def test_no_email_addresses_logged_in_reply(caplog: pytest.LogCaptureFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FLAG, "1")
    event = CalendarEvent(
        "Check-in",
        datetime(2026, 12, 10, 14, 0, tzinfo=_TZ),
        datetime(2026, 12, 10, 15, 0, tzinfo=_TZ),
        attendees=("Person Alpha",),
    )
    set_calendar_backend_for_tests(FakeCalendarBackend([event]))
    set_mail_backend_for_tests(
        FakeMailBackend(
            (
                MailMessageRow(
                    "1",
                    "alpha@example.com",
                    "Hello",
                    "2026-12-09T10:00:00+00:00",
                    body="secret body",
                ),
            )
        )
    )
    reply = build_meeting_prep_brief("Prep me for my 2 PM", data_dir=tmp_path, reference_utc=_REF)
    assert "alpha@example.com" not in reply
    assert "secret body" not in reply
    for record in caplog.records:
        assert "alpha@example.com" not in record.getMessage()
        assert "secret body" not in record.getMessage()