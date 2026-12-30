"""HEA-660: tool visibility after a hybrid router verdict."""

from __future__ import annotations

import asyncio
import json
from functools import partial
from types import SimpleNamespace

import httpx
import pytest

from hearth_nb.intent_router import resolve_turn_route
from hearth_nb.tool_prepare import WEB_PRESEARCH_TOOL_NAMES

_FLAG = "HEARTH_NB_CURRENT_QUESTION_SEARCH_ENABLED"


@pytest.mark.parametrize(
    ("prompt", "verdict", "legacy_web", "enabled_web"),
    [
        ("Will it rain in Port Azure tomorrow?", "question_no_tools", False, True),
        ("Did the Port Azure Falcons win last night?", "chitchat_no_tools", False, True),
        ("How much is Northstar Robotics stock trading for?", "question_no_tools", False, True),
        ("When does Orbit Lantern 2 come out?", "question_no_tools", False, True),
        ("When will the movie Grey Comet be released?", "question_no_tools", False, True),
        ("What time does the Port Azure Library open today?", "question_no_tools", False, True),
        ("Is Juniper Market open tonight?", "question_no_tools", False, True),
        ("Search the web for Port Azure Library events.", "question_no_tools", False, True),
        ("Search the web for the best laptops for my budget.", "web_research", True, True),
        ("Search the web for the best laptops for my budget.", "question_no_tools", False, False),
        ("Google our competitor Acme's pricing.", "web_research", True, True),
        ("Search the web for internal wiki software.", "web_research", True, True),
        ("Search the web for the city's approval ratings.", "web_research", True, True),
        ("Search the web for used cars. Don't search for red cars.", "web_research", True, True),
        ("When does Orbit Lantern 2 come out?", None, False, True),
        ("When is the v2 release of the billing service?", "question_no_tools", False, False),
        ("When is the v2 release of the billing service?", "web_research", True, False),
        ("What time does the team standup close?", "question_no_tools", False, False),
        ("What time does the team standup close?", "web_research", True, False),
        ("When will the annual update be released?", "question_no_tools", False, False),
        ("What time does Central Intake open today?", "question_no_tools", False, False),
        ("Is the museum team open tonight?", "question_no_tools", False, False),
        ("What time does the Port Azure Library open, according to my notes?", "web_research", True, False),
        ("Search the web for the price in our internal wiki.", "web_research", True, False),
        ("Search the web for the price in our internal wiki.", "question_no_tools", False, False),
        ("What time does the library open? Don't search the web.", "question_no_tools", False, False),
        ("What time does the library open? Don't search the web.", "web_research", False, False),
        ("What time does the library open? Use local sources only.", "question_no_tools", False, False),
        ("What time does the library open? Use local sources only.", "web_research", True, False),
        ("Search the web for Port Azure Library events after I approve.", "question_no_tools", False, False),
        ("Search the web for Port Azure Library events after I approve.", "web_research", True, False),
        ("How does rain form?", "question_no_tools", False, False),
        ("I hope the library opens early today.", "chitchat_no_tools", False, False),
    ],
)
def test_current_question_search_opt_in(
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
    verdict: str | None,
    legacy_web: bool,
    enabled_web: bool,
) -> None:
    def ollama_reply(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/chat"
        if verdict is None:
            raise httpx.ReadTimeout("Synthetic router timeout", request=request)
        content = json.dumps({"intent": verdict, "confidence": 0.99})
        return httpx.Response(200, json={"message": {"content": content}})

    transport = httpx.MockTransport(ollama_reply)
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
    settings = SimpleNamespace(
        intent_router_mode="hybrid",
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="qwen4:35b-a3b",
        ollama_num_ctx=4096,
    )

    def web_allowed() -> bool:
        route = asyncio.run(resolve_turn_route(prompt, settings))
        tools = route.tool_allowlist or frozenset()
        if tools & WEB_PRESEARCH_TOOL_NAMES:
            assert "search_web" in tools
            return True
        return False

    monkeypatch.delenv(_FLAG, raising=False)
    assert web_allowed() is legacy_web
    monkeypatch.setenv(_FLAG, "1")
    assert web_allowed() is enabled_web
