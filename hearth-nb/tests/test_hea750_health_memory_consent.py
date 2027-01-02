"""Health memory consent through direct chat with a synthetic disclosure."""

import pytest
import test_hea430_memory_learn

memory_conversation = test_hea430_memory_learn.conversation


@pytest.mark.parametrize("consent", ["off", "on", "revoked"])
def test_health_memory_obeys_current_opt_in(memory_conversation, monkeypatch, consent):
    monkeypatch.setenv("HEARTH_NB_SENSITIVE_MEMORY_ENABLED", "1")
    opt_in = "HEARTH_NB_HEALTH_MEMORY_OPT_IN"
    monkeypatch.delenv(opt_in, raising=False)
    if consent != "off":
        monkeypatch.setenv(opt_in, "1")

    say, store, candidates, _, _ = memory_conversation
    message = "My usual blood pressure is 120/80."
    candidates[message] = {
        "key": "blood_pressure",
        "value": "120/80",
        "health_or_medication": True,
        "health_evidence": "My usual blood pressure is 120/80",
    }
    notice = "I didn't save that. Health memory is off."

    reply = say(message)
    assert store.list_preferences() == []
    if consent == "off":
        assert "Want me to remember" not in reply
        assert reply.count(notice) == 1
    else:
        assert "Want me to remember that your blood pressure is 120/80?" in reply
        if consent == "revoked":
            monkeypatch.setenv(opt_in, "0")

    confirmation = say("Yes.")
    if consent == "on":
        assert "Saved your preference" in confirmation
        assert [(fact.key, fact.value) for fact in store.list_preferences()] == [
            ("blood_pressure", "120/80"),
        ]
        assert "blood pressure: 120/80" in say("What do you remember about me?")
    else:
        assert "Saved your preference" not in confirmation
        if consent == "revoked":
            assert confirmation.count(notice) == 1
        assert store.list_preferences() == []
        assert "anything saved about you yet" in say("What do you remember about me?")
