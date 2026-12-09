"""HEA-93: travel time end-to-end (handler, fixtures, stub finalize safety)."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
import yaml

from hearth_nb.action_verify import MSG_STUB_CALENDAR, MSG_STUB_REMINDER, ToolResultRecord
from hearth_nb.directions.fixture_data import FIXTURE_TRIPS
from hearth_nb.directions.maps_link import apple_maps_directions_url
from hearth_nb.directions.providers import MSG_PROVIDER_FAILURE, MSG_UNKNOWN_PLACE
from hearth_nb.directions.runtime import (
    MSG_NEED_HOME,
    FakeDirectionsProvider,
    reset_directions_backend_for_tests,
    set_directions_backend_for_tests,
)
from hearth_nb.directions.turn import handle_directions_turn
from hearth_nb.document_memory import hearth_db_store
from hearth_nb.flags import flag_env_value
from hearth_nb.stub_capability_reply import finalize_stub_capability_turn_reply

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals/features/hea93-travel-time.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_FLAG = "HEARTH_NB_DIRECTIONS_ENABLED"


@pytest.fixture(autouse=True)
def _reset_directions() -> None:
    reset_directions_backend_for_tests()
    yield
    reset_directions_backend_for_tests()


def _seed_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(_FLAG, "1")
    store = hearth_db_store(tmp_path)
    store.set_preference("home_address", "123 Home St, San Francisco, CA", source="test")
    set_directions_backend_for_tests(FakeDirectionsProvider())


def _turn(tmp_path: Path, text: str) -> tuple[str | None, str | None]:
    return handle_directions_turn(text, data_dir=tmp_path)


def test_flag_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_FLAG, raising=False)
    assert flag_env_value(_FLAG) is False


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_case_directions_turn(case: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    meta = case["metadata"]
    monkeypatch.setenv(_FLAG, "1")
    if meta.get("directions_eval_no_home"):
        set_directions_backend_for_tests(
            FakeDirectionsProvider(fail=bool(meta.get("directions_eval_provider_fail")))
        )
    else:
        _seed_home(monkeypatch, tmp_path)
        if meta.get("directions_eval_provider_fail"):
            set_directions_backend_for_tests(FakeDirectionsProvider(fail=True))
    prompt = case["inputs"]["prompt"]
    expected_tool = case["evaluators"][0]["ExpectedToolsCheck"]["require_tools"][0]
    for _ in range(5):
        reply, tool_name = _turn(tmp_path, prompt)
        assert reply is not None and tool_name == expected_tool
        behavior = case["evaluators"][1]["HearthBehaviorCheck"]
        for needle in behavior.get("require_substrings", []):
            assert needle in reply
        for forbidden in behavior.get("forbid_substrings", []):
            assert forbidden not in reply


def test_sfo_reply_has_distance_and_maps_link(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed_home(monkeypatch, tmp_path)
    reply, tool = _turn(tmp_path, "how long to drive to SFO?")
    trip = FIXTURE_TRIPS[0]
    assert tool == "travel_time"
    assert reply is not None
    assert str(trip.eta_minutes) in reply
    assert f"{trip.distance_miles:.1f} mi" in reply
    url = apple_maps_directions_url(
        destination="SFO",
        origin="123 Home St, San Francisco, CA",
        mode="driving",
    )
    assert url in reply


def test_unknown_place_no_invented_eta(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed_home(monkeypatch, tmp_path)
    reply, _ = _turn(tmp_path, "how long to drive to Xyzzy Unknown Plaza?")
    assert reply is not None and MSG_UNKNOWN_PLACE in reply
    assert not re.search(r"\b\d+\s*minutes?\b", reply)


def test_no_home_uses_temp_store_not_real_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolated = tmp_path / "empty-data"
    isolated.mkdir()
    other = tmp_path / "other-chat-data"
    other.mkdir()
    hearth_db_store(other).set_preference(
        "home_address", "Do Not Use This Address", source="test"
    )
    monkeypatch.setenv("HEARTH_DATA_DIR", str(isolated))
    monkeypatch.setenv(_FLAG, "1")
    set_directions_backend_for_tests(FakeDirectionsProvider())
    reply, _ = _turn(isolated, "how long to drive to SFO?")
    assert reply == MSG_NEED_HOME


def test_finalize_keeps_directions_when_calendar_substring(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "1")
    travel_body = "About 28 minutes to SFO (US-101). Open in Maps: https://maps.apple.com/"
    records = [ToolResultRecord("travel_time", travel_body, "success")]
    user_text = "How long to drive to Golden Gate Bridge for my calendar photoshoot?"
    out = finalize_stub_capability_turn_reply(user_text, travel_body, tool_results=records)
    assert out == travel_body
    assert MSG_STUB_CALENDAR not in out


def test_finalize_keeps_directions_when_reminder_substring_in_destination() -> None:
    travel_body = "About 35 minutes to Reminders Row (I-280). Open in Maps: https://maps.apple.com/"
    records = [ToolResultRecord("travel_time", travel_body, "success")]
    user_text = "how long to drive to Reminders Row?"
    out = finalize_stub_capability_turn_reply(user_text, travel_body, tool_results=records)
    assert out == travel_body
    assert MSG_STUB_REMINDER not in out


def test_chat_takes_directions_handler(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from hearth_nb import app

    _seed_home(monkeypatch, tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
    reply = asyncio.run(app.chat("how long to drive to SFO?"))
    assert "About 28 minutes" in reply
    assert "Open in Maps:" in reply


def test_provider_failure_plain_message(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed_home(monkeypatch, tmp_path)
    set_directions_backend_for_tests(FakeDirectionsProvider(fail=True))
    reply, _ = _turn(tmp_path, "how long to drive to SFO?")
    assert reply == MSG_PROVIDER_FAILURE