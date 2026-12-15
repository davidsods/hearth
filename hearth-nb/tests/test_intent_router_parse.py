"""Tolerant parsing of Nanbeige intent-router JSON (fences, trailing prose)."""

from __future__ import annotations

from hearth_nb.intent_router import TurnIntent
from hearth_nb.intent_router_models import turn_intent_from_router
from hearth_nb.intent_router_ollama import parse_intent_router_output

_THINK_OPEN = "<" + "think" + ">"
_THINK_CLOSE = "</" + "think" + ">"


def _turn_intent_from_router_text(raw: str) -> TurnIntent | None:
    parsed = parse_intent_router_output(raw)
    if parsed is None:
        return None
    return turn_intent_from_router(parsed)


def test_parse_fenced_json_after_think_prefix() -> None:
    raw = (
        f"{_THINK_OPEN}\n\n{_THINK_CLOSE}\n\n"
        '```json\n{"intent":"web_research","confidence":0.95}\n```'
    )
    assert _turn_intent_from_router_text(raw) == TurnIntent.WEB_RESEARCH


def test_parse_json_with_trailing_reasoning_prose() -> None:
    raw = (
        f"{_THINK_OPEN}\n\n{_THINK_CLOSE}\n\n"
        '{"intent":"web_research","confidence":0.9}\n\n**Reasoning:** blah'
    )
    assert _turn_intent_from_router_text(raw) == TurnIntent.WEB_RESEARCH


def test_parse_garbage_returns_none() -> None:
    assert parse_intent_router_output("not json at all") is None
    assert parse_intent_router_output('{"intent":"reminder","confidence":0.9}') is None