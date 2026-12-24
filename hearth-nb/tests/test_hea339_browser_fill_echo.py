"""HEA-339: values typed into web forms stay out of replies and page read-backs."""

import pytest
from nanobot.agent.hook import AgentHookContext
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import LLMResponse

from hearth_nb import integrity_hook
from hearth_nb.browser.scope import MASKED_VALUE, BrowserHostScope, mask_values
from hearth_nb.integrity_hook import HearthIntegrityHook, TurnIntegrityState

VALUE = "Synthetic Person"


@pytest.mark.parametrize(
    "text",
    [
        f'I filled the name with "{VALUE}".',
        f"I filled the name with “{VALUE}”.",
        f"I filled the name with '{VALUE}'.",
        f"Field 'Name' now reads {VALUE.upper()}.",
        f'The "Name: {VALUE}" label is set.',
    ],
)
def test_quoted_and_bare_values_are_masked(text):
    out = mask_values(text, [VALUE])
    assert MASKED_VALUE in out and VALUE.casefold() not in out.casefold()


def test_short_values_are_masked_only_in_quotes():
    assert mask_values('Set it to "on" for one person.', ["on"]) == f'Set it to "{MASKED_VALUE}" for one person.'


def test_longer_words_containing_a_value_are_kept():
    assert mask_values("Synthetically speaking", ["Synthetic"]) == "Synthetically speaking"


def scope_for(turn, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    return BrowserHostScope(user_turn_text=turn)


def test_model_read_back_masks_only_values_already_typed(monkeypatch):
    scope = scope_for(f'Open https://form.example/ and fill #name with "{VALUE}"', monkeypatch)
    page = f"Preview: {VALUE}"
    assert scope.mask_filled(page) == page
    scope.note_local_action(("https://form.example/", "fill", "#name", VALUE))
    assert scope.mask_filled(page) == f"Preview: {MASKED_VALUE}"


def test_final_reply_is_masked(monkeypatch):
    scope = scope_for(f'Fill #name with "{VALUE}"', monkeypatch)
    monkeypatch.setattr(integrity_hook, "browser_host_scope", lambda: scope)
    reply = f'Your name field says "{VALUE}".'
    response = LLMResponse(reply)
    hook = HearthIntegrityHook(ToolRegistry(), TurnIntegrityState(user_text="Fill the form."))
    out = hook.finalize_content(AgentHookContext(iteration=0, messages=[], response=response), reply)
    assert VALUE not in out
