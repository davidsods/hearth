"""HEA-416: eval turn matching for trace turns whose user message is redacted."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hearth_nb_dev.eval import agent_entry

_PROMPT = "Use your browser to open http://127.0.0.1:1/register/interest. Then fill #name."
_REDACTED = "[redacted browser fill]"


def _match(monkeypatch: pytest.MonkeyPatch, rows: list[dict], previous: str = "prev"):
    store = SimpleNamespace(recent_turns=lambda limit=8: rows[:limit])
    monkeypatch.setattr("hearth_nb.tracing.get_tracing", lambda settings: SimpleNamespace(store=store))
    return agent_entry._turn_for_prompt(SimpleNamespace(), _PROMPT, previous)


def test_redacted_browser_fill_turn_matches_by_recency(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"trace_id": "fill", "user_message": _REDACTED, "tools_invoked": ["browser_open", "browser_fill"]},
        {"trace_id": "prev", "user_message": "earlier prompt"},
    ]
    turn = _match(monkeypatch, rows)
    assert turn is not None and turn["trace_id"] == "fill"


def test_older_redacted_turn_is_not_matched_past_a_newer_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"trace_id": "other", "user_message": "a different prompt"},
        {"trace_id": "fill", "user_message": _REDACTED},
        {"trace_id": "prev", "user_message": "earlier prompt"},
    ]
    assert _match(monkeypatch, rows) is None


def test_redacted_turn_before_previous_trace_is_not_matched(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"trace_id": "prev", "user_message": "earlier prompt"},
        {"trace_id": "fill", "user_message": _REDACTED},
    ]
    assert _match(monkeypatch, rows) is None


def test_plain_prompt_match_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"trace_id": "same", "user_message": _PROMPT},
        {"trace_id": "prev", "user_message": "earlier prompt"},
    ]
    turn = _match(monkeypatch, rows)
    assert turn is not None and turn["trace_id"] == "same"
