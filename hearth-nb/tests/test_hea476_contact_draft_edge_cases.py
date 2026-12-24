"""HEA-476 regressions using fake Contacts and recording delivery."""

from unittest.mock import Mock

import pytest

from hearth_nb.approvals import pending_confirm_delivered
from hearth_nb.contacts import runtime
from hearth_nb.send import contact_draft
from hearth_nb.send.schema import SendRequest
from test_hea444_contact_draft import CHAT, NUMBER, OWNER, TEXT, scenario  # noqa: F401

PEER = "synthetic-peer"
PEER_BODY = "Could you bring the notes?"
PEER_PROMPT = f"Text Sam saying {PEER_BODY}"


@pytest.mark.parametrize("scenario", ["0", "1"], indirect=True)
def test_overlapping_drafts_are_bound_to_their_senders(scenario):
    turn, gate, recorder = scenario
    first_reply = turn(TEXT)
    first = gate.get_pending(CHAT)
    assert first is not None
    first_yes = f"yes:{first.action_id}"
    assert first_yes in first_reply

    second_reply = turn(PEER_PROMPT, user_id=PEER)
    second = gate.get_pending(CHAT)
    assert second is not None and second.user_id == PEER
    assert second.action_id != first.action_id
    second_yes = f"yes:{second.action_id}"
    assert second_yes in second_reply and first_yes not in second_reply
    assert gate.get_pending_by_id(CHAT, first.action_id) is not None

    assert first_yes in turn("yes")
    turn(first_yes, user_id=PEER)
    turn(f"no:{first.action_id}", user_id=PEER)
    assert not recorder.attempts
    assert "Recorded in test mode" in turn(first_yes)
    turn(first_yes)
    assert [req.text for _, req in recorder.attempts] == ["I'll be 10 minutes late"]
    assert gate.get_pending_by_id(CHAT, second.action_id) is not None
    assert "cancel" in turn("no", user_id=PEER).lower()
    turn(second_yes, user_id=PEER)
    assert gate.get_pending(CHAT) is None
    assert len(recorder.attempts) == 1


def test_unresolved_replacement_cancels_only_the_requesting_senders_draft(scenario):
    turn, gate, recorder = scenario
    turn(TEXT)
    first = gate.get_pending(CHAT)
    assert first is not None
    turn(PEER_PROMPT, user_id=PEER)
    second = gate.get_pending(CHAT)
    assert second is not None and second.user_id == PEER

    assert "I will be late" in turn("Text Alex that I will be late")
    assert gate.get_pending_by_id(CHAT, first.action_id) is None
    assert gate.get_pending_by_id(CHAT, second.action_id) is not None
    turn(f"yes:{first.action_id}")
    assert not recorder.attempts
    turn(f"yes:{second.action_id}", user_id=PEER)
    assert [req.text for _, req in recorder.attempts] == [PEER_BODY]


def test_telegram_receipts_and_buttons_stay_bound_to_each_draft(scenario):
    turn, gate, recorder = scenario
    turn(TEXT)
    first = gate.get_pending(CHAT)
    assert first is not None
    turn(PEER_PROMPT, user_id=PEER)
    second = gate.get_pending(CHAT)
    assert second is not None and second.user_id == PEER
    for mid, pending in [(10, first), (20, second)]:
        assert pending_confirm_delivered(pending)
        assert gate.mark_confirm_delivered(
            pending.action_id, chat_id=CHAT, user_id=pending.user_id, message_ids=[mid],
        )

    first_yes = f"yes:{first.action_id}"
    gate.handle_user_reply(
        CHAT, first_yes, user_id=OWNER, expected_approval_id=first.action_id, telegram_message_ids=(30, 20),
    )
    assert not recorder.attempts
    assert "Recorded in test mode" in gate.handle_approval_callback(
        chat_id=CHAT, user_id=OWNER, approved=True, approval_id=first.action_id, message_id=10,
    )
    assert gate.get_pending_by_id(CHAT, second.action_id) is not None
    assert "Recorded in test mode" in gate.handle_user_reply(
        CHAT, f"yes:{second.action_id}", user_id=PEER,
        expected_approval_id=second.action_id, telegram_message_ids=(31, 20),
    )
    assert [req.text for _, req in recorder.attempts] == ["I'll be 10 minutes late", PEER_BODY]


@pytest.mark.parametrize("topic", [
    "The venue changed!  Meet at the north entrance.",
    "Can we use the small room? Please bring the projector.",
])
def test_topic_preserves_all_text_after_internal_punctuation(scenario, topic):
    turn, gate, recorder = scenario
    reply = turn(f"Text Sam about {topic}")
    pending = gate.get_pending(CHAT)
    assert pending is not None and topic in reply
    assert pending.payload["text"] == topic
    assert not recorder.attempts
    turn(f"yes:{pending.action_id}")
    assert [req for _, req in recorder.attempts] == [SendRequest(NUMBER, "imessage", topic)]


@pytest.mark.parametrize(("address", "separator"), [
    ('"sam.late"@example.test', " that "),
    ('"sam:  and that team"@example.test', ": "),
    (r'"Sam\"Late@home"@example.test', " saying "),
])
def test_quoted_address_bypasses_contacts_and_is_sent_literally(scenario, monkeypatch, address, separator):
    turn, gate, recorder = scenario
    monkeypatch.setenv("HEARTH_NB_SEND_ALLOWED_RECIPIENTS", address)
    monkeypatch.setenv("HEARTH_NB_CONTACTS_ENABLED", "0")

    def unexpected_lookup(_query):
        pytest.fail("A typed address must bypass Contacts.")

    monkeypatch.setattr(contact_draft, "find_contacts", unexpected_lookup)
    reply = turn(f"Email {address}{separator}I may be late.")
    pending = gate.get_pending(CHAT)
    assert pending is not None and address in reply
    assert pending.payload["recipient"] == address
    yes = f"yes:{pending.action_id}"
    assert yes in turn("yes")
    assert not recorder.attempts
    turn(yes)
    turn(yes)
    assert [req for _, req in recorder.attempts] == [
        SendRequest(address, "email", "I may be late.", "(no subject)"),
    ]


@pytest.mark.parametrize("address", [
    '""@example.test',
    '"sam"@@example.test',
    '"sam:team@example.test',
    '"sam: team@example.test',
    '"sam":tag@example.test',
    '"sam:team"@@example.test',
    '"sam":tag"team ops"@example.test',
])
def test_invalid_quoted_address_is_rejected_without_contact_lookup(scenario, monkeypatch, address):
    turn, gate, recorder = scenario
    other_address = "other@example.test"
    monkeypatch.setenv("HEARTH_NB_SEND_ALLOWED_RECIPIENTS", other_address)
    cards = (runtime.ContactCard("other", "Synthetic Contact", nickname=address, emails=(other_address,)),)
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeContactsBackend(cards))
    lookup = Mock(wraps=contact_draft.find_contacts)
    monkeypatch.setattr(contact_draft, "find_contacts", lookup)

    reply = turn(f"Email {address} that Third draft.")

    lookup.assert_not_called()
    assert gate.get_pending(CHAT) is None
    assert not recorder.attempts
    assert reply == "That email address is unusable. You can copy this draft:\nThird draft."


@pytest.mark.parametrize("prompt", [
    'Email "Lee" Miller that Third draft.',
    'Email my "Lee" Miller that Third draft.',
])
def test_quoted_nickname_resolves_through_contacts(scenario, monkeypatch, prompt):
    turn, gate, recorder = scenario
    address = "lee@example.test"
    name = '"Lee" Miller'
    monkeypatch.setenv("HEARTH_NB_SEND_ALLOWED_RECIPIENTS", address)
    cards = (runtime.ContactCard("lee", name, emails=(address,)),)
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeContactsBackend(cards))
    lookup = Mock(wraps=contact_draft.find_contacts)
    monkeypatch.setattr(contact_draft, "find_contacts", lookup)

    reply = turn(prompt)

    lookup.assert_called_once_with(name)
    pending = gate.get_pending(CHAT)
    assert pending is not None and pending.payload["recipient"] == address
    yes = f"yes:{pending.action_id}"
    assert all(value in reply for value in (address, "Third draft.", yes))
    assert yes in turn("yes")
    assert not recorder.attempts
    turn(yes)
    assert [req for _, req in recorder.attempts] == [
        SendRequest(address, "email", "Third draft.", "(no subject)"),
    ]


@pytest.mark.parametrize("scenario", ["0", "1"], indirect=True)
def test_direct_email_draft_from_other_sender_preserves_contact_draft(scenario, monkeypatch):
    from hearth_nb.approvals import ImpactTag

    turn, gate, recorder = scenario
    other_address = "other@example.test"
    monkeypatch.setenv("HEARTH_NB_SEND_ALLOWED_RECIPIENTS", f"{NUMBER},{other_address}")
    turn("Text Sam saying First draft.")
    first = gate.get_pending(CHAT)
    assert first is not None and first.user_id == OWNER

    second_prompt = gate.request(
        CHAT,
        action_type="send_outbound_message",
        impact=ImpactTag.OUTBOUND,
        summary=f"Send email to {other_address}",
        payload={"recipient": other_address, "channel": "email", "text": "Second draft."},
        user_id=PEER,
    )
    assert "Replacing" not in second_prompt
    assert gate.get_pending_by_id(CHAT, first.action_id) is not None
    assert "Recorded in test mode" in turn(f"yes:{first.action_id}")
    assert [req.text for _, req in recorder.attempts] == ["First draft."]
