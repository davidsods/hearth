"""KEYLESS-DEFAULT: default nb web search needs no Tavily key (hermetic)."""

from __future__ import annotations

import asyncio
import builtins
import getpass
import logging
import re

import httpx
import pytest

from hearth_nb import web_search_runtime as runtime
from hearth_nb.tools.pool import build_hearth_tool_pool

# The runtime reads HEARTH_TAVILY_API_KEY; the bare name is covered too.
_KEY_VARS = ("TAVILY_API_KEY", "HEARTH_TAVILY_API_KEY")
_SENTINEL = "tvly-SENTINEL0123456789abcdefghijklmnop"
_KEY_SHAPED = re.compile(r"tvly-[A-Za-z0-9]{8,}|\b[A-Za-z0-9]{32,}\b")


@pytest.fixture
def web(monkeypatch, tmp_path, caplog):
    """Default config with no key, empty keychain, fake engines and no prompts."""
    state: dict = {"engines": [], "keychain": [], "posts": [], "rows": [{"href": "https://ok.test/page"}]}
    state["keychain_key"] = ""
    monkeypatch.setenv("HOME", str(tmp_path))
    # An inherited egress log would trigger real DNS lookups and file appends.
    for name in (*_KEY_VARS, "HEARTH_WEB_RESEARCH_ENABLED", "HEARTH_EGRESS_LOG"):
        monkeypatch.delenv(name, raising=False)

    class FakeDDGS:
        def __init__(self, **_: object) -> None:
            pass

        def __enter__(self) -> FakeDDGS:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def text(self, query: str, *, max_results: int, backend: str) -> list:
            state["engines"].append(backend)
            return state["rows"]

    def keychain(argv, **_: object):
        assert argv[:4] == ["security", "find-generic-password", "-s", "hearth-tavily"]
        state["keychain"].append(argv)
        key = state["keychain_key"]
        return type("Result", (), {"returncode": 0 if key else 44, "stdout": key, "stderr": ""})()

    def post(url: str, **kwargs: object) -> httpx.Response:
        state["posts"].append((url, kwargs.get("json")))
        return httpx.Response(401, request=httpx.Request("POST", url))

    def no_prompt(*_: object, **__: object) -> str:
        pytest.fail("web search must never prompt the user")

    monkeypatch.setattr("ddgs.DDGS", FakeDDGS)
    monkeypatch.setattr(runtime.subprocess, "run", keychain)
    monkeypatch.setattr(runtime.httpx, "post", post)
    monkeypatch.setattr(builtins, "input", no_prompt)
    monkeypatch.setattr(getpass, "getpass", no_prompt)
    monkeypatch.setattr(runtime, "_BACKEND_COOLDOWNS", {})
    monkeypatch.setattr(runtime, "_SESSION_BLOCKED_BACKENDS", set())
    caplog.set_level(logging.DEBUG)
    return state


def _search() -> str:
    tool = next(t for t in build_hearth_tool_pool() if t.name == "search_web")
    return str(asyncio.run(tool.execute("hearth keyless search")))


def _output(caplog, capsys) -> str:
    captured = capsys.readouterr()
    messages = [record.getMessage() for record in caplog.records]
    return "\n".join([*messages, captured.out, captured.err])


def _assert_no_key_talk(text: str) -> None:
    assert not re.search(r"tavily|api[ _-]?key|missing key", text, re.IGNORECASE), text
    assert not _KEY_SHAPED.search(text), text


def test_default_search_uses_free_rotation_without_key(web, caplog, capsys) -> None:
    result = _search()
    assert "https://ok.test/page" in result
    assert "TOOL_ERROR" not in result
    assert web["engines"] == [runtime._SEARCH_BACKENDS[0]]
    # A successful free search never even looks for a Tavily key.
    assert web["keychain"] == []
    assert web["posts"] == []
    _assert_no_key_talk(_output(caplog, capsys) + result)


def test_exhausted_rotation_without_key_stays_silent_about_keys(web, caplog, capsys) -> None:
    web["rows"] = []
    result = _search()
    assert "TOOL_ERROR" in result
    assert web["engines"] == [*runtime._SEARCH_BACKENDS, *runtime._SUPPLEMENT_BACKENDS]
    assert len(web["keychain"]) == 1
    assert web["posts"] == []
    _assert_no_key_talk(_output(caplog, capsys) + result)


@pytest.mark.parametrize("rows", [[{"href": "https://ok.test/page"}], []], ids=["free-ok", "fallback"])
@pytest.mark.parametrize("source", ["env", "keychain"])
def test_configured_key_never_reaches_logs(web, monkeypatch, caplog, capsys, rows, source) -> None:
    if source == "env":
        for name in _KEY_VARS:
            monkeypatch.setenv(name, _SENTINEL)
    else:
        web["keychain_key"] = f"{_SENTINEL}\n"
    web["rows"] = rows
    result = _search()
    # The optional slot is only used after the free rotation fails.
    assert [body["api_key"] for _, body in web["posts"]] == ([] if rows else [_SENTINEL])
    # The keychain is read only when the fallback needs a key the env lacks.
    assert len(web["keychain"]) == (1 if source == "keychain" and not rows else 0)
    text = _output(caplog, capsys) + result
    assert _SENTINEL not in text
    assert not _KEY_SHAPED.search(text), text
