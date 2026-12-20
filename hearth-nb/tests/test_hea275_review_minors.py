"""HEA-275: review minors from #430 (acceptance cases).

- /why eval turns go through the production Telegram command registration.
- The 7-tool cap boundary (no live route offers >=8 eligible tools yet).
- The roundtrip grader's expect_trace_model assertion.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("hearth_nb_dev")

REPO = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------- /why registration


def _why_settings(tmp_path: Path) -> Any:
    from hearth_nb.app import HearthSettings

    return HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
        intent_router_mode="deterministic",
        tracing_enabled=True,
        telegram_allowed_chat_ids=(111_111_111,),
        telegram_allow_unrestricted=False,
    )


def _run_why(settings: Any, tmp_path: Path) -> str:
    from hearth_nb_dev.eval.telegram_entry import run_eval_telegram_turn

    return asyncio.run(
        run_eval_telegram_turn(
            settings, tmp_path, prompt="/why", inbound_document=None, prior_messages=None
        )
    )


def test_why_eval_turn_uses_registered_command_handler(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from nanobot.channels.telegram.runtime import TelegramChannel

    monkeypatch.setenv("HEARTH_NB_WHY_ENABLED", "1")
    parent_start = TelegramChannel.__dict__["_start_app"]
    reply = _run_why(_why_settings(tmp_path), tmp_path)
    assert reply == "No prior reply in this chat yet."
    # The offline startup swap is restored afterwards.
    assert TelegramChannel.__dict__["_start_app"] is parent_start

    # The registered handler is what answers: wrapping it changes the reply,
    # which a direct call that bypassed registration would not show.
    from hearth_nb.channels.telegram import HearthTelegramChannel

    registered = HearthTelegramChannel._hearth_on_why

    async def _wrapped(self: Any, update: Any, context: Any) -> None:
        await registered(self, update, context)
        await update.effective_message.reply_text("registered-handler-marker")

    monkeypatch.setattr(HearthTelegramChannel, "_hearth_on_why", _wrapped)
    assert _run_why(_why_settings(tmp_path), tmp_path) == "registered-handler-marker"


def test_why_eval_turn_fails_when_registration_is_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.channels.telegram import HearthTelegramChannel

    monkeypatch.setenv("HEARTH_NB_WHY_ENABLED", "1")
    original = HearthTelegramChannel._start_app

    async def _start_without_why(self: Any) -> None:
        await original(self)
        if self._app is not None:
            for group, handlers in list(self._app.handlers.items()):
                for handler in list(handlers):
                    if getattr(handler, "commands", None) == frozenset({"why"}):
                        self._app.remove_handler(handler, group)

    monkeypatch.setattr(HearthTelegramChannel, "_start_app", _start_without_why)
    assert _run_why(_why_settings(tmp_path), tmp_path) == ""


def test_why_eval_turn_fails_when_registration_is_miswired(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.channels.telegram import HearthTelegramChannel

    monkeypatch.setenv("HEARTH_NB_WHY_ENABLED", "1")

    async def _other(self: Any, update: Any, context: Any) -> None:
        del self, context
        await update.effective_message.reply_text("miswired")

    monkeypatch.setattr(HearthTelegramChannel, "_hearth_on_why", _other)
    assert _run_why(_why_settings(tmp_path), tmp_path) == "miswired"


# ---------------------------------------------------------------- 7-tool cap boundary


def _eligible_names(count: int) -> list[str]:
    return ["search_web", "research_web_page"] + [f"mcp_synthetic_{i}" for i in range(count - 2)]


@pytest.mark.parametrize(("eligible", "expected"), [(6, 6), (7, 7), (8, 7), (12, 7)])
def test_seven_tool_cap_boundary(eligible: int, expected: int) -> None:
    from hearth_nb.tool_prepare import MAX_OFFERED_TOOLS_PER_TURN, resolve_offered_tool_names

    assert MAX_OFFERED_TOOLS_PER_TURN == 7
    names = _eligible_names(eligible)
    offered = resolve_offered_tool_names(names, profile="all", user_turn_text="hello")
    assert len(offered) == expected
    assert set(offered) <= set(names)


def test_cap_keeps_catalog_priority_at_boundary() -> None:
    from hearth_nb.tool_prepare import cap_offered_tools

    names = _eligible_names(8)
    offered = cap_offered_tools(list(reversed(names)))
    assert len(offered) == 7
    # Uncatalogued mcp_ tools sort after catalog tools, so they are the ones dropped.
    assert offered[:2] == ["search_web", "research_web_page"]


def test_no_builtin_live_route_offers_eight_eligible_tools() -> None:
    """Documents why the boundary lives in this unit test rather than a dataset case."""
    from hearth_nb.intent_router import route_from_intent
    from hearth_nb.tools.catalog import tool_name_offered_to_model

    prompts = [
        "Find my budget spreadsheet on this Mac",
        "organize the files in Downloads",
        "Please look up the capital of France on the web",
        "add milk to my list",
        "save my preference",
        "list my reminders",
        "what's on my calendar tomorrow",
        "show my notes",
    ]
    for prompt in prompts:
        route = route_from_intent(prompt)
        allow = route.tool_allowlist or frozenset()
        eligible = [n for n in allow if tool_name_offered_to_model(n)]
        assert len(eligible) < 8, (prompt, eligible)


# ---------------------------------------------------------------- roundtrip trace model


def _suite(tmp_path: Path, extra: str) -> Path:
    path = tmp_path / "suite.yaml"
    path.write_text(
        "name: t\ncases:\n  - name: m\n    message: hi\n    expect_regex: ok\n"
        "    max_latency_s: 30\n" + extra,
        encoding="utf-8",
    )
    return path


def test_expect_trace_model_loaded_from_hea46_suite() -> None:
    from hearth_nb_dev.telegram_roundtrip import load_suite

    suite = load_suite(REPO / "evals/roundtrip/hea46-active-model.yaml")
    case = next(c for c in suite.cases if c.name == "hea46-what-model")
    assert case.expect_trace_model == "nanbeige"
    assert case.needs_trace


@pytest.mark.parametrize("bad", ["''", "'  '", "3", "[]"])
def test_expect_trace_model_must_be_non_empty_string(tmp_path: Path, bad: str) -> None:
    from hearth_nb_dev.telegram_roundtrip import RoundtripUsage, load_suite

    with pytest.raises(RoundtripUsage, match="expect_trace_model"):
        load_suite(_suite(tmp_path, f"    expect_trace_model: {bad}\n"))


def _grade(tmp_path: Path, trace: dict[str, Any] | None) -> list[str]:
    from hearth_nb_dev.telegram_roundtrip import grade_attempt, load_suite

    case = load_suite(_suite(tmp_path, "    expect_trace_model: nanbeige\n")).cases[0]
    return grade_attempt(case, "ok", 0.1, trace)


def test_trace_model_assertion_passes_for_nanbeige(tmp_path: Path) -> None:
    assert _grade(tmp_path, {"model": "nanbeige/Nanbeige4.3-3B:q6_k", "spans": []}) == []
    assert _grade(
        tmp_path,
        {"model": "", "spans": [{"kind": "model", "attrs": {"model": "Nanbeige4.3-3B"}}]},
    ) == []


def test_trace_model_assertion_fails_for_other_or_missing_model(tmp_path: Path) -> None:
    failures = _grade(tmp_path, {"model": "gpt-oss:20b", "spans": []})
    assert failures and "gpt-oss:20b" in failures[0]
    failures = _grade(tmp_path, {"model": "", "spans": []})
    assert failures and "records no model" in failures[0]
    failures = _grade(
        tmp_path,
        {
            "model": "nanbeige/Nanbeige4.3-3B:q6_k",
            "spans": [{"kind": "model", "attrs": {"model": "gpt-oss:20b"}}],
        },
    )
    assert failures and "gpt-oss:20b" in failures[0]
    failures = _grade(
        tmp_path,
        {
            "model": "",
            "spans": [{"kind": "model", "attrs": {"response_model": "nanbeige/Nanbeige4.3-3B"}}],
        },
    )
    assert failures == []
    failures = _grade(tmp_path, None)
    assert failures and "no HEA-77 trace" in failures[0]
