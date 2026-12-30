"""Conversation-level direct and reply-target consent for HEA-430, using synthetic model outputs."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from nanobot.providers.base import LLMResponse

from hearth_nb import finalize_reply, memory_learn, research_ollama
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore, _TELEGRAM_REPLY_IDS
from hearth_nb.app import HearthOllamaProvider, HearthSettings, chat
from hearth_nb.document_memory import hearth_db_store
from hearth_nb.notebook.backend import HearthDbNotebookBackend
from hearth_nb.notebook.store import get_person_by_name, list_active_notes, list_active_people, upsert_person
from hearth_nb.preference_turn import save_preference_tool_result
from hearth_nb.reply_prompt_guard import SAFE_SYSTEM_PROMPT_LEAK_REPLY
from hearth_nb.tools.notebook import notebook_tools
from hearth_nb.tools.registry import wrap_tool
from hearth_nb.turn import pipeline


@pytest.fixture
def conversation(tmp_path, monkeypatch):
    for name in ("HEARTH_HEARTH_DB", "HEARTH_DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(memory_learn.MEMORY_LEARN_FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "0")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_NB_THREAD_HISTORY_ENABLED", "0")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="synthetic-model",
        ollama_num_ctx=4096,
        ollama_api_key="synthetic",
        ollama_keep_alive="0s",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path,
        intent_router_mode="deterministic",
    )
    candidates = {}
    classifier_inputs = []
    provider_messages = []
    transcript = {}
    classifier = research_ollama.ollama_json_chat
    replies = {
        "I collect stamps.": "Here is the updated file: synthetic guard fixture.",
    }

    def model_completion(request):
        assert request.url.path == "/api/chat"
        body = json.loads(request.content)
        data = json.loads(body["messages"][-1]["content"])
        classifier_inputs.append(data)
        candidate = candidates.get(data["message"], {"key": "", "value": ""})
        if candidate is None:
            return httpx.Response(503)
        return httpx.Response(200, json={"message": {"content": json.dumps(candidate)}})

    async def classify(settings, **kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(model_completion)) as client:
            return await classifier(settings, client=client, **kwargs)

    async def respond(self, messages, **kwargs):
        provider_messages.append(messages)
        if messages[-1]["content"] == "Which seats should I pick for my next flight?":
            known = "seat_preference: aisle seats" in messages[0]["content"]
            content = "Pick aisle seats." if known else "Any seat is fine."
        else:
            content = replies.get(messages[-1]["content"], "Thanks for telling me.")
        return LLMResponse(content=content, finish_reason="stop")

    monkeypatch.setattr(research_ollama, "ollama_json_chat", classify)
    monkeypatch.setattr(HearthOllamaProvider, "chat", respond)
    monkeypatch.setattr(HearthOllamaProvider, "chat_stream", respond)

    def say(
        text, *, chat_id="synthetic-chat", user_id="synthetic-user", delivered=True,
        trace_channel="hearth-nb", telegram_ids=None, typed=True, local_history=False, **kwargs,
    ):
        history = transcript.setdefault(chat_id, [])
        kwargs.setdefault("prior_messages", history.copy())
        ids = _TELEGRAM_REPLY_IDS.set(telegram_ids)
        try:
            reply = asyncio.run(chat(
                text, settings=replace(settings, thread_history_enabled=local_history),
                chat_id=chat_id, user_id=user_id, trace_channel=trace_channel,
                prefetch_eligible=typed, **kwargs,
            ))
        finally:
            _TELEGRAM_REPLY_IDS.reset(ids)
        if delivered:
            history.extend([("user", text), ("assistant", reply)])
        return reply

    return say, hearth_db_store(tmp_path), candidates, classifier_inputs, provider_messages


@pytest.mark.parametrize(("message", "key", "value"), [
    ("I prefer aisle seats.", "seat_preference", "aisle seats"),
    ("I'm vegetarian.", "diet", "vegetarian"),
    ("My daughter starts school in September.", "daughter_school_start", "September"),
])
def test_yes_saves_only_after_offer_and_reviews(conversation, message, key, value):
    say, store, candidates, _, _ = conversation
    candidates[message] = {"key": key, "value": value}
    offer = say(message)
    assert "Thanks for telling me." in offer
    assert f"Want me to remember that your {key.replace('_', ' ')} is {value}?" in offer
    assert store.list_preferences() == []
    assert value in say("Yes, please.")
    fact = store.get_preference(key)
    assert fact is not None and fact.value == value
    assert f"1. {key.replace('_', ' ')}: {value}" in say("What do you remember about me?")
    assert "Want me to remember" not in say(message)


def test_card_number_layout_preference_can_be_confirmed(conversation):
    say, store, candidates, _, _ = conversation
    message = "I prefer a card number layout."
    candidates[message] = {"key": "display_preference", "value": "a card number layout"}
    assert "Want me to remember" in say(message)
    assert store.list_preferences() == []
    assert "Saved your preference" in say("yes")
    fact = store.get_preference("display_preference")
    assert fact is not None and fact.value == "a card number layout"


def test_later_conversation_uses_the_saved_fact(conversation):
    say, _, candidates, _, provider_messages = conversation
    message = "I prefer aisle seats."
    candidates[message] = {"key": "seat_preference", "value": "aisle seats"}
    assert "Want me to remember" in say(message)
    say("yes")
    assert "Pick aisle seats" in say("Which seats should I pick for my next flight?", chat_id="later")
    assert "seat_preference: aisle seats" in provider_messages[-1][0]["content"]


def test_offer_replaced_by_prompt_leak_guard_cannot_be_confirmed(conversation):
    say, store, candidates, classifier_inputs, _ = conversation
    candidates["I collect stamps."] = {"key": "hobby", "value": "stamps"}
    assert say("I collect stamps.") == SAFE_SYSTEM_PROMPT_LEAK_REPLY
    assert classifier_inputs[-1]["message"] == "I collect stamps."
    say("yes")
    assert store.list_preferences() == []


def test_offer_stripped_from_final_reply_cannot_be_confirmed(conversation, monkeypatch):
    say, store, candidates, _, _ = conversation
    candidates["I'm vegetarian."] = {"key": "diet", "value": "vegetarian"}
    monkeypatch.setattr(
        finalize_reply, "block_system_prompt_leak_reply",
        lambda reply, **_: reply.split("\n\nWant me to remember", 1)[0],
    )
    assert say("I'm vegetarian.") == "Thanks for telling me."
    say("yes")
    assert store.list_preferences() == []


def test_runner_only_offer_cannot_be_confirmed(conversation):
    say, store, candidates, _, _ = conversation
    source = "I'm vegetarian."
    candidates[source] = {"key": "diet", "value": "vegetarian"}
    reply = say(source, delivered=False, local_history=True)
    assert "Want me to remember" in reply
    say("yes", local_history=True, prior_messages=None)
    assert store.list_preferences() == []


@pytest.mark.parametrize("message", [
    "My password is SYNTHETIC-fixture-47! and I always prefer green.",
    "My bank account number is 000011112222, and I prefer train travel.",
    "I prefer aisle seats for this flight.",
    "Don't save this, but I prefer aisle seats.",
    "Good morning!",
])
def test_fixed_screening_skips_the_classifier(conversation, message):
    say, store, candidates, classifier_inputs, _ = conversation
    candidates[message] = {"key": "seat_preference", "value": "aisle seats"}
    assert "Want me to remember" not in say(message)
    assert classifier_inputs == []
    assert store.list_preferences() == []


@pytest.mark.parametrize(("message", "key", "value", "classifier_allowed"), [
    *[
        (f"{disclosure}, and I prefer aisle seats.", "seat_preference", "aisle seats", False)
        for disclosure in (
            "My account: 0427",
            "My account number is: 0427",
            "My account number is: AB1",
            "My account number is (0427)",
            "My account number was 0427",
            "My a/c no is 0427",
            "My card is 0427",
            "My card number is 0427",
            "My credit card 4111",
            "My debit card=0427",
            "Acct 0427",
            "My ID is AB1234",
            "My ID is: AB1234",
            "My ID is #AB1234",
            "My ID is - AB1234",
            "My DL# 123",
            "My license: Z7",
            "My passport TEST42Z",
            "My PIN is 0427",
            "My PIN 0427",
            "PIN: 0427",
            "My CVV is 123",
        )
    ],
    pytest.param(
        "My acct. no. is 0427, and I prefer aisle seats.",
        "seat_preference", "aisle seats", False, id="short-account-number",
    ),
    pytest.param(
        "My passport number is TEST42Z, and I prefer aisle seats.",
        "seat_preference", "aisle seats", False, id="alphanumeric-passport",
    ),
    pytest.param(
        "I prefer aisle seats.", "government_id", "aisle seats", True, id="sensitive-candidate-key",
    ),
    pytest.param(
        "I prefer the label ID.", "government", "ID", True, id="sensitive-key-and-value",
    ),
    pytest.param(
        "I prefer the label AB1234.", "id", "AB1234", True, id="short-id-candidate",
    ),
])
def test_disclosures_cannot_be_confirmed_into_memory(conversation, message, key, value, classifier_allowed):
    say, store, candidates, classifier_inputs, _ = conversation
    candidates[message] = {"key": key, "value": value}
    disclosure_reply = say(message)
    assert [item["message"] for item in classifier_inputs] == ([message] if classifier_allowed else [])
    confirmation_reply = say("yes")
    assert "Want me to remember" not in disclosure_reply
    assert "Saved your preference" not in confirmation_reply
    assert store.list_preferences() == []
    assert "anything saved about you yet" in say("What do you remember about me?")


@pytest.mark.parametrize("candidate", [
    {"key": "", "value": ""},
    {"key": "diet", "value": "vegetarian"},
    {"key": "password", "value": "well"},
    None,
])
def test_empty_ungrounded_sensitive_or_unavailable_model_fails_closed(conversation, candidate):
    say, store, candidates, classifier_inputs, _ = conversation
    candidates["I'm doing well, thanks."] = candidate
    assert "Want me to remember" not in say("I'm doing well, thanks.")
    assert len(classifier_inputs) == 1
    assert store.list_preferences() == []


def test_bare_yes_is_scoped_and_expires_after_intervening_turn(conversation):
    say, store, candidates, _, _ = conversation
    message = "I'm vegetarian."
    candidates[message] = {"key": "diet", "value": "vegetarian"}
    assert "Want me to remember" in say(message)
    say("yes", chat_id="unrelated")
    say("yes", user_id="other-user")
    assert store.list_preferences() == []
    assert "anything saved" in say("What do you remember about me?")
    say("yes")
    assert store.list_preferences() == []


def test_ambiguous_yes_and_save_tools_cannot_bypass_consent(conversation):
    say, store, candidates, _, _ = conversation
    message = "I prefer aisle seats."
    candidates[message] = {"key": "seat_preference", "value": "aisle seats"}
    assert "Want me to remember" in say(message)
    assert save_preference_tool_result(
        store, key="seat_preference", value="aisle seats", user_turn_text=message
    ).startswith("TOOL_ERROR")
    say("Yes for this trip, but don't save it.")
    say("yes")
    assert store.list_preferences() == []


def test_confirmation_after_timeout_does_not_save(conversation, monkeypatch):
    say, store, candidates, _, _ = conversation
    candidates["I'm vegetarian."] = {"key": "diet", "value": "vegetarian"}
    monkeypatch.setattr(memory_learn, "monotonic", lambda: 100)
    assert "Want me to remember" in say("I'm vegetarian.")
    monkeypatch.setattr(memory_learn, "monotonic", lambda: 401)
    say("yes")
    assert store.list_preferences() == []


def test_default_off_leaves_existing_preference_behavior(conversation, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    say, store, candidates, classifier_inputs, _ = conversation
    monkeypatch.delenv(memory_learn.MEMORY_LEARN_FLAG)
    candidates["I'm vegetarian."] = {"key": "diet", "value": "vegetarian"}
    assert "Want me to remember" not in say("I'm vegetarian.")
    assert classifier_inputs == []
    assert store.list_preferences() == []
    assert "Saved your preference" in say("Remember that my favorite color is teal.")
    assert store.get_preference("favorite_color").value == "teal"


def test_existing_preference_clarification_still_runs_with_learning_on(conversation, monkeypatch):
    say, store, _, classifier_inputs, _ = conversation
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    assert say("Remember that my favorite color is.") == "What value should I save for that preference?"
    assert classifier_inputs == []
    assert store.list_preferences() == []


def test_notebook_cannot_save_a_person_fact_before_yes(conversation, monkeypatch):
    say, store, candidates, _, _ = conversation
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    candidates["My daughter is Mira."] = {"key": "daughter_name", "value": "Mira"}
    assert "Want me to remember" in say("My daughter is Mira.")
    assert list_active_people(HearthDbNotebookBackend(store)) == []
    assert store.list_preferences() == []
    say("yes")
    assert "Mira: your daughter" in say("What do you remember about me?")
    assert say("What is my daughter's name?") == "Your daughter is Mira."


def test_wrapped_notebook_writes_cannot_bypass_consent(conversation, tmp_path, monkeypatch):
    say, store, candidates, _, _ = conversation
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(store.path))
    backend = HearthDbNotebookBackend(store)
    upsert_person(backend, name="Ada", relationship="sister")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "pending.db"))
    tools = {tool.name: wrap_tool(tool, gate=gate, chat_id="synthetic-chat") for tool in notebook_tools()}
    message = "My daughter is Mira."
    candidates[message] = {"key": "daughter_name", "value": "Mira"}
    assert "Want me to remember" in say(message)

    for tool, args in [
        ("remember_person", {"name": "Mira", "relationship": "daughter"}),
        ("remember_person", {"name": "Ada", "relationship": "daughter"}),
        ("add_note", {"body": message}),
    ]:
        assert str(asyncio.run(tools[tool].execute(**args))).startswith("TOOL_ERROR")
    assert get_person_by_name(backend, "Mira") is None
    assert get_person_by_name(backend, "Ada").relationship == "sister"
    assert list_active_notes(backend) == []
    assert store.list_preferences() == []

    assert "Saved Mira as your daughter" in say("yes")
    assert get_person_by_name(backend, "Mira").relationship == "daughter"
    assert get_person_by_name(backend, "Ada").relationship == "sister"


@pytest.mark.parametrize(("message", "existing"), [
    ("Actually my daughter is Mira.", None),
    ("Actually, my daughter is Mira.", None),
    ("Actually Mira is my daughter.", "Ada"),
    ("Please remember that actually my daughter is Mira.", None),
    ("Correction: my daughter is Mira.", None),
    ("Quick correction: Mira is my daughter.", "Ada"),
    ("I meant my daughter is Mira.", "Ada"),
    ("My daughter is Mira, not Ada.", "Ada"),
])
def test_notebook_relationship_correction_never_offers_or_saves(conversation, monkeypatch, message, existing):
    say, store, candidates, classifier_inputs, _ = conversation
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    backend = HearthDbNotebookBackend(store)
    if existing:
        upsert_person(backend, name=existing, relationship="daughter")
    candidates[message] = {"key": "daughter_name", "value": "Mira"}

    assert "Want me to remember" not in say(message)
    assert [person.name for person in list_active_people(backend)] == ([existing] if existing else [])
    assert classifier_inputs == []
    say("yes")
    assert [person.name for person in list_active_people(backend)] == ([existing] if existing else [])
    assert store.list_preferences() == []


def test_notebook_fact_with_actually_in_value_still_requires_yes(conversation, monkeypatch):
    say, store, candidates, _, _ = conversation
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    message = "Mira prefers the film Love Actually."
    candidates[message] = {"key": "mira_preferences", "value": "the film Love Actually"}
    backend = HearthDbNotebookBackend(store)

    assert "Want me to remember" in say(message)
    assert list_active_people(backend) == []
    say("yes")
    assert [person.preferences for person in list_active_people(backend)] == ["the film Love Actually"]


def test_already_saved_notebook_relationship_is_not_offered(conversation, monkeypatch):
    say, store, candidates, classifier_inputs, _ = conversation
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    upsert_person(HearthDbNotebookBackend(store), name="Mira", relationship="daughter")
    candidates["My daughter is Mira."] = {"key": "daughter_name", "value": "Mira"}
    assert "Want me to remember" not in say("My daughter is Mira.")
    assert classifier_inputs[-1]["message"] == "My daughter is Mira."


def test_legacy_preference_preparation_and_finalization_with_learning_on(conversation, monkeypatch):
    say, store, _, classifier_inputs, _ = conversation
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    reply = say("Remember that my favorite color is teal.")
    assert "Thanks for telling me." in reply
    assert "Want me to remember" in reply
    assert classifier_inputs == []
    assert store.list_preferences() == []
    say("yes")
    assert say("What is my favorite color?") == "Your favorite color is teal."


def test_direct_decline_does_not_save(conversation):
    say, store, candidates, _, _ = conversation
    message = "I'm vegetarian."
    candidates[message] = {"key": "diet", "value": "vegetarian"}
    assert "Want me to remember" in say(message)
    assert "won't save" in say("No, thanks.")
    say("yes")
    assert store.list_preferences() == []


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_matching_reply_target_resolves_current_offer(conversation, answer):
    say, store, candidates, _, _ = conversation
    message = "I'm vegetarian."
    candidates[message] = {"key": "diet", "value": "vegetarian"}
    offer = say(message, response_message_id="active-offer")
    assert "Want me to remember" in offer
    assert store.list_preferences() == []
    reply = say(answer, reply_target_message_id="active-offer", prior_messages=None)
    if answer == "yes":
        assert "Saved your preference" in reply
        assert store.get_preference("diet").value == "vegetarian"
    else:
        assert "won't save" in reply
        assert store.list_preferences() == []


@pytest.mark.parametrize(("target_id", "include_quote"), [(None, True), ("older-offer", True), ("older-offer", False)])
def test_unrelated_reply_cannot_confirm_even_with_identical_text(conversation, target_id, include_quote):
    say, store, candidates, _, _ = conversation
    message = "I'm vegetarian."
    candidates[message] = {"key": "diet", "value": "vegetarian"}
    older = say(message, response_message_id="older-offer")
    assert "Want me to remember" in older
    assert say(message, response_message_id="active-offer") == older
    say("yes", reply_target_text=older if include_quote else None, reply_target_message_id=target_id)
    say("yes")
    assert store.list_preferences() == []


def test_reply_target_cannot_confirm_offer_without_a_bound_message_id(conversation):
    say, store, candidates, _, _ = conversation
    candidates["I'm vegetarian."] = {"key": "diet", "value": "vegetarian"}
    offer = say("I'm vegetarian.")
    assert "Want me to remember" in offer
    say("yes", reply_target_text=offer, reply_target_message_id="unbound-offer")
    assert store.list_preferences() == []


@pytest.mark.parametrize("threaded", [False, True])
def test_telegram_cannot_resolve_a_pending_offer(conversation, threaded):
    say, store, candidates, _, _ = conversation
    message = "I'm vegetarian."
    candidates[message] = {"key": "diet", "value": "vegetarian"}
    offer = say(message, source_message_id="10", response_message_id="11")
    assert "Want me to remember" in offer
    say(
        "yes", trace_channel="telegram", source_message_id="13",
        telegram_ids=(13, 11 if threaded else None),
        reply_target_text=offer if threaded else None, typed=not threaded,
        reply_target_message_id="11" if threaded else None,
        prior_messages=None if threaded else [("user", message), ("assistant", offer)],
    )
    assert store.list_preferences() == []


def test_reply_target_cannot_confirm_an_offer_removed_by_the_reply_guard(conversation, monkeypatch):
    say, store, candidates, _, _ = conversation
    candidates["I'm vegetarian."] = {"key": "diet", "value": "vegetarian"}
    monkeypatch.setattr(
        finalize_reply, "block_system_prompt_leak_reply",
        lambda reply, **_: reply.split("\n\nWant me to remember", 1)[0],
    )
    reply = say("I'm vegetarian.", response_message_id="guarded-offer")
    say("yes", reply_target_text=reply, reply_target_message_id="guarded-offer", prior_messages=None)
    assert store.list_preferences() == []


def test_reply_target_cannot_confirm_an_offer_removed_before_chat_returns(conversation, monkeypatch):
    say, store, candidates, _, _ = conversation
    candidates["I'm vegetarian."] = {"key": "diet", "value": "vegetarian"}
    run_handler_pipeline = pipeline.run_handler_pipeline

    async def strip_offer(ctx):
        reply = await run_handler_pipeline(ctx)
        return reply.split("\n\nWant me to remember", 1)[0]

    monkeypatch.setattr(pipeline, "run_handler_pipeline", strip_offer)
    assert say("I'm vegetarian.", response_message_id="filtered-offer") == "Thanks for telling me."
    say("yes", reply_target_message_id="filtered-offer", prior_messages=None)
    assert store.list_preferences() == []


@pytest.mark.parametrize("typed", [False, True])
def test_telegram_turn_does_not_create_an_offer(conversation, typed):
    say, store, candidates, classifier_inputs, _ = conversation
    message = "I'm vegetarian."
    candidates[message] = {"key": "diet", "value": "vegetarian"}
    assert "Want me to remember" not in say(message, trace_channel="telegram", typed=typed, prior_messages=None)
    assert classifier_inputs == []
    say("yes", trace_channel="telegram")
    assert store.list_preferences() == []


def test_telegram_explicit_preference_cannot_create_an_offer_or_save(conversation, monkeypatch):
    say, store, _, classifier_inputs, _ = conversation
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    reply = say("Remember that my favorite color is teal.", trace_channel="telegram")
    assert "Want me to remember" not in reply
    assert classifier_inputs == []
    assert store.list_preferences() == []
