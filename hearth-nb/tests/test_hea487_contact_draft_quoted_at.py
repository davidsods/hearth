"""HEA-487 regressions with fake Contacts and recording delivery."""

from unittest.mock import Mock

import pytest

from hearth_nb.contacts import runtime
from hearth_nb.send import contact_draft
from test_hea444_contact_draft import CHAT, scenario  # noqa: F401


@pytest.mark.parametrize(("prompt", "nickname"), [
    ('Email "Lee" @example.test that Third draft.', '"Lee"'),
    ('Email "Lee" :tag@example.test that Third draft.', '"Lee"'),
    ('Email "Lee" :tag @example.test: Third draft.', '"Lee"'),
    (r'Email "Lee\"Team" :tag@example.test that Third draft.', r'"Lee\"Team"'),
    (r'Email "Lee\" that @example.test that Third draft.', r'"Lee\"'),
    (r'Email \"Lee\" :tag@example.test that Third draft.', r'\"Lee\"'),
    (r'Email \"Lee" that @example.test that Third draft.', r'\"Lee"'),
    (r'Email my \"Lee" saying @example.test that Third draft.', r'\"Lee"'),
    ('Email <"Lee" :tag@example.test> that Third draft.', '<"Lee"'),
    ('Email <"Lee": tag@example.test> that Third draft.', '<"Lee"'),
    ('Email Lee <"Team" that @example.test> that Third draft.', 'Lee <"Team"'),
    ('Email <"Lee" @example.test> that Third draft.', '<"Lee" @example.test>'),
    ('Email Lee "Team":tag@example.test that Third draft.', 'Lee "Team"'),
    ('Email "Lee".: tag@example.test that Third draft.', '"Lee".'),
    ('Email "Lee" : tag part@example.test that Third draft.', '"Lee"'),
    ('Email "Lee".tag : part two@example.test: Third draft.', '"Lee".tag'),
    (r'Email "Lee\"Team" . : tag part@example.test saying Third draft.', r'"Lee\"Team" .'),
])
def test_malformed_quoted_recipient_fails_closed(scenario, monkeypatch, prompt, nickname):
    turn, gate, recorder = scenario
    address = "other@example.test"
    monkeypatch.setenv("HEARTH_NB_SEND_ALLOWED_RECIPIENTS", address)
    cards = (runtime.ContactCard("other", "Synthetic Contact", nickname=nickname, emails=(address,)),)
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeContactsBackend(cards))
    lookup = Mock(wraps=contact_draft.find_contacts)
    monkeypatch.setattr(contact_draft, "find_contacts", lookup)

    reply = turn(prompt)

    lookup.assert_not_called()
    assert gate.get_pending(CHAT) is None
    assert not recorder.attempts
    assert reply.startswith("That email address is unusable.")


@pytest.mark.parametrize(("name", "separator", "body"), [
    ('"Lee" Miller', " that ", "Third draft."),
    ('"Lee" Miller', " that ", "Share the draft with jordan@example.test."),
    ('"Lee" Miller', ": ", "Third draft."),
    ('"Lee" Miller', ": ", "Share with jordan@example.test."),
    ('"Lee" Miller', ": ", "jordan@example.test should see this."),
    ('"Lee" Miller', " : ", "Share with jordan@example.test."),
    ('"Lee" Miller', " : ", "jordan@example.test should see this."),
    ('"Lee" Miller', " : ", "Tell jordan@example.test that the meeting moved."),
    ('"Lee"', " : ", "jordan@example.test should see this."),
    ('"Lee".', ": ", "Share with jordan@example.test."),
    ('"Lee <" Miller', ": ", "Share with jordan@example.test."),
    (r'"Lee\"Team" Miller', ": ", "Share with jordan@example.test."),
])
def test_quoted_nickname_still_drafts_to_contact(scenario, monkeypatch, name, separator, body):
    turn, gate, recorder = scenario
    address = "lee@example.test"
    monkeypatch.setenv("HEARTH_NB_SEND_ALLOWED_RECIPIENTS", address)
    cards = (runtime.ContactCard("lee", name, emails=(address,)),)
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.FakeContactsBackend(cards))
    lookup = Mock(wraps=contact_draft.find_contacts)
    monkeypatch.setattr(contact_draft, "find_contacts", lookup)

    reply = turn(f"Email {name}{separator}{body}")

    lookup.assert_called_once_with(name)
    pending = gate.get_pending(CHAT)
    assert pending is not None and pending.payload["recipient"] == address
    assert pending.payload["text"] == body
    assert f"yes:{pending.action_id}" in reply
    assert not recorder.attempts
