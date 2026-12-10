"""HEA-255 permission probe (unit + eval twins)."""

from __future__ import annotations

import asyncio
import ctypes
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from hearth_nb.permission_check.messages import ProcessIdentity, current_process_identity
from hearth_nb.permission_check.probe import (
    FakePermissionProbeBackend,
    _AEDesc,
    _configure_ae_lib,
    automation_status_from_osstatus,
    format_permission_report,
    probe_permissions,
    reset_permission_probe_backend_for_tests,
    set_permission_probe_backend_for_tests,
)
from hearth_nb.permission_check.turn import handle_permission_check_turn, permission_check_turn_reply, user_message_requests_permission_check
from hearth_nb.turn.completion import complete_handler_path
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.handlers.permission_check import PermissionCheckHandler
from hearth_nb.turn.protocol import HandlerResult
from hearth_nb_dev.eval.permission_fixture import apply_permission_eval_fixture, clear_permission_eval_fixture

_REPO = Path(__file__).resolve().parents[2]
_FLAG = "HEARTH_NB_PERMISSION_CHECK_ENABLED"
_CASES = yaml.safe_load((_REPO / "evals/features/hea255-permission-check.yaml").read_text())["cases"]
_FORBIDDEN_LEAKS = ("/Users/", "LAUNCH_JOB_LABEL", "XPC_SERVICE_NAME", "parent pid", "executable:")


@pytest.fixture(autouse=True)
def _reset() -> None:
    clear_permission_eval_fixture()
    reset_permission_probe_backend_for_tests()


def test_routing_and_reread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "1")
    assert user_message_requests_permission_check("Check permissions.")
    backend = FakePermissionProbeBackend({"calendars": "granted"})
    set_permission_probe_backend_for_tests(backend)
    assert probe_permissions().entries[0].state == "granted"
    backend._states["calendars"] = "denied"
    assert probe_permissions().entries[0].state == "denied"


def test_turn_reply_redacts_process_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "1")
    monkeypatch.setenv("LAUNCH_JOB_LABEL", "com.hearth.nb.secret")
    set_permission_probe_backend_for_tests(FakePermissionProbeBackend({"calendars": "denied", "reminders": "granted"}))
    reply = permission_check_turn_reply("check permissions")
    assert reply and "Calendars: denied" in reply and "process kind:" in reply
    for needle in _FORBIDDEN_LEAKS:
        assert needle not in reply
    assert "launchd agent" in reply


def test_format_report_uses_allowlisted_process_fields() -> None:
    report = probe_permissions(
        identity=ProcessIdentity("python3.12", "com.hearth.test", "terminal"),
    )
    text = format_permission_report(report)
    assert "bundle id: com.hearth.test" in text
    assert "process kind: terminal" in text
    assert "/Users/" not in text


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_twin(case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "1")
    assert apply_permission_eval_fixture(case["metadata"])
    reply = handle_permission_check_turn(case["inputs"]["prompt"])
    assert reply
    spec = case["evaluators"][0]["HearthBehaviorCheck"]
    for needle in spec.get("require_substrings", []):
        assert needle in reply
    for forbidden in spec.get("forbid_substrings", []):
        assert forbidden not in reply
    for needle in _FORBIDDEN_LEAKS:
        assert needle not in reply


def test_handler_runs_finalize_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "1")
    set_permission_probe_backend_for_tests(FakePermissionProbeBackend({"calendars": "granted"}))
    seen: list[str] = []
    monkeypatch.setattr(
        "hearth_nb.turn.completion.finalize_turn_reply",
        lambda _user, reply, **_kw: seen.append(reply) or "sanitized-reply",
    )
    handler = PermissionCheckHandler()
    ctx = TurnContext(
        user_text="check permissions",
        settings=MagicMock(data_dir=Path("/tmp/x")),
        config=MagicMock(),
        chat_id="c",
        trace_channel="test",
        history=None,
        turn_route=MagicMock(),
        provider=MagicMock(aclose=AsyncMock()),
        registry=MagicMock(),
        approval_gate=None,
        state=MagicMock(user_text="check permissions", tool_results=[]),
        prior_messages=None,
        channel_deliveries=None,
        system_prompt=None,
        model_user_text=None,
        doc_view=None,
        file_context=None,
        source_message_id=None,
        reply_target_text=None,
        user_id=None,
    )
    outcome = asyncio.run(handler.handle(ctx))
    assert isinstance(outcome, HandlerResult) and outcome.run_finalize_reply
    final = asyncio.run(complete_handler_path(ctx, outcome))
    assert final == "sanitized-reply"
    assert seen and "Mac permissions" in seen[0]


def test_ae_determine_binding_four_argtypes() -> None:
    class _FakeFn:
        argtypes: list[object] | None = None
        restype: type | None = None

    class FakeLib:
        AECreateDesc = _FakeFn()
        AEDisposeDesc = _FakeFn()
        AEDeterminePermissionToAutomateTarget = _FakeFn()

    _create, _dispose, determine = _configure_ae_lib(FakeLib())  # type: ignore[arg-type]
    assert determine.argtypes is not None
    assert len(determine.argtypes) == 4
    assert determine.argtypes[0] == ctypes.POINTER(_AEDesc)
    assert determine.argtypes[1] == ctypes.c_uint32
    assert determine.argtypes[2] == ctypes.c_uint32
    assert determine.argtypes[3] == ctypes.c_uint8
    assert determine.restype == ctypes.c_int32


@pytest.mark.parametrize(
    ("osstatus", "expected"),
    [
        (0, "granted"),
        (-1743, "denied"),
        (-1744, "not_determined"),
        (-600, "unknown"),
        (-1, "unknown"),
    ],
)
def test_ae_determine_osstatus_mapping(osstatus: int, expected: str) -> None:
    assert automation_status_from_osstatus(osstatus) == expected


def test_launchd_kind_without_leaking_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAUNCH_JOB_LABEL", "com.hearth.nb")
    ident = current_process_identity()
    assert ident.process_kind == "launchd agent"
    text = format_permission_report(probe_permissions(identity=ident))
    assert "launchd agent" in text
    assert "com.hearth.nb" not in text or "bundle id:" in text
    assert "LAUNCH_JOB_LABEL" not in text