"""Per-turn plan and extraction fixtures for hermetic research evals."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any


@contextmanager
def use_research_eval_fixture(fixture: str | Mapping[str, Any] | None) -> Iterator[Mapping[str, Any] | None]:
    overrides = fixture if isinstance(fixture, Mapping) else {}
    if path := fixture if isinstance(fixture, str) else overrides.get("fixture_file"):
        fixture = {**json.loads((Path(__file__).resolve().parents[4] / path).read_text()), **overrides}
    if fixture is None:
        yield None
        return

    from hearth_nb.research_turn import _EXTRACT_HOOK, _PLAN_HOOK
    from hearth_nb.trip_planning import TripSelection, _TRIP_SELECTION_HOOK

    questions = fixture["questions"]
    pages = fixture["pages"]
    if not isinstance(questions, list) or len(questions) < 3 or not all(
        isinstance(question, str) and question.strip() for question in questions
    ):
        raise ValueError("research fixture requires at least three sub-questions")

    async def plan(_topic: str, _settings: object) -> list[str]:
        return questions

    async def extract(
        _question: str, url: str, _plain: str, _settings: object
    ) -> list[tuple[str, str]]:
        page = pages.get(url)
        return [(page["claim"], url)] if page is not None else []

    async def select() -> TripSelection:
        return TripSelection.model_validate({"options": fixture["trip_options"]})

    plan_token = _PLAN_HOOK.set(plan)
    extract_token = _EXTRACT_HOOK.set(extract)
    trip_token = _TRIP_SELECTION_HOOK.set(select if "trip_options" in fixture else None)
    try:
        yield fixture
    finally:
        _TRIP_SELECTION_HOOK.reset(trip_token)
        _EXTRACT_HOOK.reset(extract_token)
        _PLAN_HOOK.reset(plan_token)
