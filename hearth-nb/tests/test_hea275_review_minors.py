"""HEA-275: review minors from #430 (acceptance cases).

- /why eval turns go through the production Telegram command registration.
- The 7-tool cap boundary (no live route offers >=8 eligible tools yet).
- The roundtrip grader's expect_trace_model assertion.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytest.importorskip("hearth_nb_dev")

REPO = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------- /why registration


@pytest.fixture
def isolated_telegram_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    # Browser tests can load these modules first. Keep the real channel guard active.
    for name in ("nanobot.webui", "nanobot.gateway", "nanobot.webui.remote_pairing"):
        monkeypatch.delitem(sys.modules, name, raising=False)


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
    with pytest.MonkeyPatch.context() as imports:
        # Earlier tests can load nanobot's Web UI. Start this turn with a clean
        # import state so the production guard still catches imports during startup.
        for name in ("nanobot.webui", "nanobot.gateway", "nanobot.webui.remote_pairing"):
            imports.delitem(sys.modules, name, raising=False)

        from hearth_nb_dev.eval.telegram_entry import run_eval_telegram_turn

        return asyncio.run(
            run_eval_telegram_turn(
                settings, tmp_path, prompt="/why", inbound_document=None, prior_messages=None
            )
        )


@pytest.mark.parametrize("webui_loaded", [False, True], ids=["normal", "webui-preloaded"])
@pytest.mark.usefixtures("isolated_telegram_imports")
def test_why_eval_turn_uses_registered_command_handler(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, webui_loaded: bool
) -> None:
    from nanobot.channels.telegram.runtime import TelegramChannel

    if webui_loaded:
        monkeypatch.setitem(sys.modules, "nanobot.webui", ModuleType("nanobot.webui"))
    prior_webui = sys.modules.get("nanobot.webui")
    monkeypatch.setenv("HEARTH_NB_WHY_ENABLED", "1")
    parent_start = TelegramChannel.__dict__["_start_app"]
    reply = _run_why(_why_settings(tmp_path), tmp_path)
    assert reply == "No prior reply in this chat yet."
    assert sys.modules.get("nanobot.webui") is prior_webui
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


@pytest.mark.usefixtures("isolated_telegram_imports")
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


@pytest.mark.usefixtures("isolated_telegram_imports")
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


@pytest.mark.usefixtures("isolated_telegram_imports")
def test_offline_telegram_eval_respects_nanobot_handler_precedence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from nanobot.channels.telegram import runtime
    from telegram.ext import ApplicationHandlerStop, MessageHandler, filters

    monkeypatch.setenv("HEARTH_NB_WHY_ENABLED", "1")
    original_start = runtime.TelegramChannel._start_app
    original_request = runtime.HTTPXRequest

    async def not_network(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("offline startup attempted an HTTP request")

    monkeypatch.setattr(original_request, "do_request", not_network)
    observed: list[Any] = []

    async def intercept(_update: Any, _context: Any) -> None:
        await _update.effective_message.reply_text("upstream handler took precedence")
        raise ApplicationHandlerStop

    async def upstream_changed(self: Any) -> None:
        await original_start(self)
        assert self._app_ready.is_set()
        assert self._app.updater.running
        self._app.add_handler(MessageHandler(filters.Regex(r"^/why$"), intercept), group=-2)
        observed.append(self._app)

    monkeypatch.setattr(runtime.TelegramChannel, "_start_app", upstream_changed)
    assert _run_why(_why_settings(tmp_path), tmp_path) == "upstream handler took precedence"
    assert runtime.HTTPXRequest is original_request
    assert len(observed) == 1
    assert not observed[0].running
    assert not observed[0].updater.running


@pytest.mark.usefixtures("isolated_telegram_imports")
def test_offline_telegram_startup_failure_restores_transport_and_stops_polling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from nanobot.channels.telegram import runtime

    monkeypatch.setenv("HEARTH_NB_WHY_ENABLED", "1")
    original_start = runtime.TelegramChannel._start_app
    original_request = runtime.HTTPXRequest
    observed: list[Any] = []

    async def fail_after_start(self: Any) -> None:
        await original_start(self)
        observed.append(self._app)
        raise RuntimeError("synthetic startup failure")

    monkeypatch.setattr(runtime.TelegramChannel, "_start_app", fail_after_start)
    with pytest.raises(RuntimeError, match="synthetic startup failure"):
        _run_why(_why_settings(tmp_path), tmp_path)
    assert runtime.HTTPXRequest is original_request
    assert len(observed) == 1
    assert not observed[0].running
    assert not observed[0].updater.running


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
