"""HEA-302: failed Mail draft turns must never look like successful saves."""

import re
from pathlib import Path
from unittest.mock import Mock

import pytest

from hearth_nb.mail import drafts
from hearth_nb.mail.runtime import FakeMailBackend, MailMessageRow, PermissionState

_SUCCESS = re.compile(r"(saved a draft|updated the draft)", re.IGNORECASE)
_NEW = "reply to Sam saying Thursday works"
_EDIT = "change it to Friday works"


@pytest.fixture
def mailbox(monkeypatch: pytest.MonkeyPatch) -> FakeMailBackend:
    fake = FakeMailBackend((MailMessageRow("1", "Sam <sam@example.com>", "Lunch", ""),))
    monkeypatch.setattr(drafts, "_backend", lambda: fake)
    return fake


def _turn(text: str, data_dir: Path) -> tuple[str, str]:
    turn = drafts.TelegramDraftTurn(reply_to_id=None)
    token = drafts.telegram_draft_turn.set(turn)
    try:
        reply = drafts.handle_draft_turn(text, chat_id="test", data_dir=data_dir)
    finally:
        drafts.telegram_draft_turn.reset(token)
    assert reply
    return reply, turn.saved_draft_id


@pytest.mark.parametrize(
    ("error", "request_text"),
    [
        ("denied", _NEW),
        ("timeout", _NEW),
        ("message_not_found", _NEW),  # JXA only looks up the source message on create.
        ("content_not_set", _NEW),
        ("denied", _EDIT),
        ("timeout", _EDIT),
        ("content_not_set", _EDIT),
    ],
)
def test_failed_save_never_reports_success(
    error: str,
    request_text: str,
    mailbox: FakeMailBackend,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    existing_id = None
    if request_text == _EDIT:
        _, existing_id = _turn(_NEW, tmp_path)
        assert existing_id in mailbox.drafts
    before = mailbox.drafts.copy()
    save = Mock(return_value={"error": error})
    monkeypatch.setattr(mailbox, "save_draft", save)

    reply, recorded_id = _turn(request_text, tmp_path)

    save.assert_called_once()
    assert save.call_args.kwargs["draft_id"] == existing_id
    assert _SUCCESS.search(reply) is None
    assert not recorded_id
    assert mailbox.drafts == before
    assert drafts.active_draft_for_chat("test", tmp_path) is None


@pytest.mark.parametrize("permission", ["denied", "unavailable"])
def test_failed_search_never_reports_success(
    permission: PermissionState, mailbox: FakeMailBackend, tmp_path: Path
) -> None:
    mailbox.permission = permission
    reply, recorded_id = _turn(_NEW, tmp_path)
    assert _SUCCESS.search(reply) is None
    assert not recorded_id
    assert not mailbox.drafts


@pytest.mark.parametrize(
    ("request_text", "failure_text"),
    [
        ("reply to Sam about Saved a Draft saying hi", "couldn't find"),
        (_NEW, "More than one sender"),
    ],
)
def test_lookup_failure_details_never_look_like_success(
    request_text: str, failure_text: str, mailbox: FakeMailBackend, tmp_path: Path
) -> None:
    mailbox.messages += (
        MailMessageRow("2", "Sam Updated the Draft <sam2@example.com>", "Lunch", ""),
    )
    reply, recorded_id = _turn(request_text, tmp_path)
    assert failure_text in reply
    assert _SUCCESS.search(reply) is None
    assert not recorded_id
    assert not mailbox.drafts


def test_successful_save_and_edit_match_regex(mailbox: FakeMailBackend, tmp_path: Path) -> None:
    created, draft_id = _turn(_NEW, tmp_path)
    edited, edited_id = _turn(_EDIT, tmp_path)

    created_match = _SUCCESS.search(created)
    edited_match = _SUCCESS.search(edited)
    assert created_match and created_match.group().lower() == "saved a draft"
    assert edited_match and edited_match.group().lower() == "updated the draft"
    assert draft_id and edited_id == draft_id
    assert mailbox.drafts == {draft_id: ("1", "Hi Sam,\n\nFriday works.")}
