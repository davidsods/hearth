"""HEA-100: package tracking (hermetic: fake page fetch, tmp_path state)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.config.schema import Config

from hearth_nb import package_tracking as pt
from hearth_nb.flags import flag_env_value
from hearth_nb.integrity_hook import TurnIntegrityState
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.handlers.package_tracking import PackageTrackingHandler
from hearth_nb.turn_policy import TurnRoute
from hearth_nb.web_search_runtime import HttpsFetchResult, clear_eval_web_transport, install_eval_web_transport

_SAMPLES = {
    "UPS": "1Z999AA10123456784 1Z5R89390357567127 1Z879E930346834440 1Z410E7W0392751591 1Z8V92A70367203024 1ZXX3150YW44070023",
    "USPS": "9400111899223197428490 9205590164917312751089 9300120111410471677883 9505500000000000000000 70160910000112345678 EC123456785US",
    "FedEx": "986578788855 477179081230 799531274483 790535312317 961102098829000 9611020987654312345672",
    "DHL": "3318810025 8487135506 7777777770 1234567891 JJD000390007811920000 JD014600003828000000",
    "Amazon": "TBA000000000000 TBA123456789012 TBA502887274000 TBA303456789000 TBA999999999999 tba618092700000",
}
_YAML = Path(__file__).resolve().parents[2] / "evals/features/hea100-package-tracking.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_UPS = "1Z999AA10123456784"


@pytest.fixture
def page(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "true")
    state = {"body": "<p>Status: In Transit</p><p>Last scan: Reno, NV</p><p>ETA: Dec 10</p>"}

    async def fetch(url: str):
        return HttpsFetchResult(ok=False) if state["body"] is None else state["body"]

    install_eval_web_transport(fetch=fetch)
    yield state
    clear_eval_web_transport()


def _turn(tmp_path: Path, text: str) -> str | None:
    return asyncio.run(pt.handle_package_turn(text, chat_id="c", data_dir=tmp_path))


def _check(tmp_path: Path) -> list[str]:
    sent: list[str] = []

    async def deliver(chat_id: str, body: str) -> None:
        sent.append(body)

    asyncio.run(pt.check_watches(tmp_path, deliver))
    return sent


def test_flag_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_PACKAGE_TRACKING_ENABLED", raising=False)
    assert flag_env_value("HEARTH_NB_PACKAGE_TRACKING_ENABLED") is False


def test_carrier_detection_on_30_samples() -> None:
    pairs = [(carrier, n) for carrier, row in _SAMPLES.items() for n in row.split()]
    assert len(pairs) == 30
    assert [(pt.detect_carrier(n), n) for _, n in pairs] == pairs
    assert pt.parse_request("9400 1118 9922 3197 4284 90") == ("status", "9400111899223197428490")


def test_other_messages_are_left_alone() -> None:
    for text in ("4155551234", "call me at 4155551234", "remind me to return 1Z999AA10123456784 friday",
                 "what is 123456789012 * 3", "where is the library", "tell me when dinner is ready"):
        assert pt.parse_request(text) is None, text


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_prompts_reply_on_5_runs(case: dict, page: dict, tmp_path: Path) -> None:
    for body in (page["body"], None):  # reachable, then unreachable
        page["body"] = body
        for _ in range(5):
            reply = _turn(tmp_path, case["inputs"]["prompt"])
            assert case["evaluators"][1]["HearthBehaviorCheck"]["require_substrings"][0] in reply
            assert ("in transit" if body else "couldn't reach the carrier") in reply


def test_page_boilerplate_is_not_a_delivery() -> None:
    page = "<li>In transit</li><li>Delivered</li><p>Status: Not delivered</p><script>Status: Delivered</script>"
    assert pt.parse_status(page).state is None


def test_delivered_alert_fires_once(page: dict, tmp_path: Path) -> None:
    assert "Reno, NV" in _turn(tmp_path, _UPS)
    assert "tell you" in _turn(tmp_path, "tell me when it's delivered")
    _turn(tmp_path, "tell me when it's delivered")  # retry registers nothing new
    assert _check(tmp_path) == []
    page["body"] = None
    assert _check(tmp_path) == []
    page["body"] = "<p>Your package was delivered.</p>"

    async def broken(chat_id: str, body: str) -> None:
        raise OSError("offline")

    asyncio.run(pt.check_watches(tmp_path, broken))  # failed send is retried
    sent = _check(tmp_path)
    assert len(sent) == 1 and "delivered" in sent[0]
    assert _check(tmp_path) == []
    assert "I'll check" not in _turn(tmp_path, "tell me when it's delivered")
    assert _check(tmp_path) == []


def test_stop_missing_number_and_web_off(page: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "Send me the tracking number" in _turn(tmp_path, "where's my package?")
    _turn(tmp_path, f"tell me when {_UPS} is delivered")
    assert "Stopped watching" in _turn(tmp_path, "stop watching my package")
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "false")
    assert "web access is turned off" in _turn(tmp_path, _UPS)


def test_chat_takes_the_fixed_path(page: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb import app

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")  # nothing listens
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
    monkeypatch.setenv("HEARTH_NB_PACKAGE_TRACKING_ENABLED", "1")
    assert "in transit" in asyncio.run(app.chat(f"where's my package? {_UPS}"))


@pytest.mark.parametrize("prompt", [
    f"Where is my package? Tracking number {_UPS}",
    f"Where's my order, tracking # {_UPS}",
    f"Where is my package? tracking: {_UPS}",
])
def test_where_question_with_tracking_label(prompt: str, page: dict, tmp_path: Path) -> None:
    assert pt.parse_request(prompt) == ("status", _UPS)
    page["body"] = "<p>Track your package</p>"
    reply = _turn(tmp_path, prompt)
    assert reply is not None
    assert f"UPS {_UPS}" in reply
    assert "couldn't read a status" in reply


@pytest.mark.parametrize("prompt", [
    "where is my package? tracking number 12345",
    f"where is my package? tracking number {_UPS} is what the seller gave me",
])
def test_tracking_label_still_requires_a_strict_match(prompt: str) -> None:
    assert pt.parse_request(prompt) is None


def test_handler_traces_only_status_fetches(page: dict, tmp_path: Path) -> None:
    tracing_hook = Mock(spec=["record_deterministic_tool"])
    ctx = TurnContext(
        user_text="Where is my package?",
        settings=SimpleNamespace(data_dir=tmp_path),
        config=Config(),
        chat_id="c",
        trace_channel="test",
        history=None,
        turn_route=TurnRoute(),
        provider=None,
        registry=ToolRegistry(),
        approval_gate=None,
        state=TurnIntegrityState(user_text="Where is my package?"),
        prior_messages=None,
        channel_deliveries=None,
        system_prompt=None,
        model_user_text=None,
        doc_view=None,
        file_context=None,
        source_message_id=None,
        reply_target_text=None,
        user_id=None,
        tracing_hook=tracing_hook,
    )
    handler = PackageTrackingHandler()
    result = asyncio.run(handler.handle(ctx))
    assert result is not None and "Send me the tracking number" in result.reply
    tracing_hook.record_deterministic_tool.assert_not_called()

    ctx.user_text = f"Where is my package? Tracking number {_UPS}"
    result = asyncio.run(handler.handle(ctx))
    assert result is not None and f"UPS {_UPS}: in transit" in result.reply
    tracing_hook.record_deterministic_tool.assert_called_once_with("track_package")
    tracing_hook.reset_mock()

    ctx.user_text = "tell me when it's delivered"
    result = asyncio.run(handler.handle(ctx))
    assert result is not None and "I'll check" in result.reply
    tracing_hook.record_deterministic_tool.assert_called_once_with("track_package")
    tracing_hook.reset_mock()

    ctx.user_text = "stop watching my package"
    result = asyncio.run(handler.handle(ctx))
    assert result is not None and "Stopped watching" in result.reply
    result = asyncio.run(handler.handle(ctx))
    assert result is not None and "I wasn't watching" in result.reply
    tracing_hook.record_deterministic_tool.assert_not_called()
