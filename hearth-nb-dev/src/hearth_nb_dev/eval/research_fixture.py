"""Per-turn plan and extraction fixtures for hermetic research evals."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any


@contextmanager
def use_research_eval_fixture(fixture: Mapping[str, Any] | None) -> Iterator[None]:
    if fixture is None:
        yield
        return

    from hearth_nb.research_turn import _EXTRACT_HOOK, _PLAN_HOOK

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

    plan_token = _PLAN_HOOK.set(plan)
    extract_token = _EXTRACT_HOOK.set(extract)
    try:
        yield
    finally:
        _EXTRACT_HOOK.reset(extract_token)
        _PLAN_HOOK.reset(plan_token)
