"""HEA-255 permission probe (unit + eval twins)."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import plistlib
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from hearth_nb.permission_check import probe as probe_mod
from hearth_nb.permission_check.messages import ProcessIdentity, current_process_identity
from hearth_nb.permission_check.responsible import display_path, responsible_binary, shebang_interpreter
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
    # Hermetic by default: never hit the real TCC/AppleEvents probe from a unit test
    # (the live 'bund' Notes probe can block on macOS). Tests needing states set their own fake.
    set_permission_probe_backend_for_tests(FakePermissionProbeBackend({}))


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
        (-600, "app_not_running"),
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


class _RecordingFn:
    def __init__(self, ret: int) -> None:
        self.ret = ret
        self.calls: list[tuple[object, ...]] = []
        self.argtypes: list[object] | None = None
        self.restype: type | None = None

    def __call__(self, *args: object) -> int:
        self.calls.append(args)
        return self.ret


def _fake_ae(monkeypatch: pytest.MonkeyPatch, determine_ret: int) -> object:
    class FakeLib:
        AECreateDesc = _RecordingFn(0)
        AEDisposeDesc = _RecordingFn(0)
        AEDeterminePermissionToAutomateTarget = _RecordingFn(determine_ret)

    monkeypatch.setattr(probe_mod.sys, "platform", "darwin")
    monkeypatch.setattr(probe_mod.ctypes.util, "find_library", lambda _n: "/fake/ApplicationServices")
    monkeypatch.setattr(probe_mod.ctypes, "CDLL", lambda _p: FakeLib)
    return FakeLib


@pytest.mark.parametrize(("ret", "expected"), [(0, "granted"), (-600, "app_not_running")])
def test_automation_uses_bund_descriptor_and_never_prompts(
    monkeypatch: pytest.MonkeyPatch, ret: int, expected: str
) -> None:
    lib = _fake_ae(monkeypatch, ret)
    assert probe_mod._automation_direct("com.apple.mail") == expected
    (create_args,) = lib.AECreateDesc.calls  # type: ignore[attr-defined]
    assert create_args[0] == 0x62756E64 == int.from_bytes(b"bund", "big")
    assert create_args[2] == len(b"com.apple.mail")
    (determine_args,) = lib.AEDeterminePermissionToAutomateTarget.calls  # type: ignore[attr-defined]
    assert determine_args[3] == 0  # askUserIfNeeded stays false
    assert len(lib.AEDisposeDesc.calls) == 1  # type: ignore[attr-defined]



def test_automation_probe_is_bounded_when_target_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def _hang(*_a: object, **kw: object) -> None:
        assert kw.get("timeout") == probe_mod._AUTOMATION_TIMEOUT_S
        raise subprocess.TimeoutExpired(cmd="probe", timeout=probe_mod._AUTOMATION_TIMEOUT_S)

    monkeypatch.setattr(probe_mod.sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", _hang)
    assert probe_mod._automation("com.apple.Notes") == "unknown"


def test_automation_probe_reads_child_state(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    class _Done:
        stdout = "granted\n"

    monkeypatch.setattr(probe_mod.sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: _Done())
    assert probe_mod._automation("com.apple.mail") == "granted"


def test_app_not_running_fix_tells_user_to_open_app(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "1")
    set_permission_probe_backend_for_tests(
        FakePermissionProbeBackend({"automation_mail": "app_not_running", "automation_notes": "app_not_running"})
    )
    text = format_permission_report(probe_permissions(identity=ProcessIdentity("python3.12", None, "terminal")))
    assert "Automation (Mail): app not running" in text
    assert "open Mail yourself and re-check" in text and "open Notes yourself and re-check" in text
    assert "never launches" in text


def test_contacts_missing_reports_support_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe_mod.sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "Contacts", None)  # import Contacts -> ImportError
    assert probe_mod._contacts_status() == "support_not_installed"
    set_permission_probe_backend_for_tests(FakePermissionProbeBackend({"contacts": "support_not_installed"}))
    report = probe_permissions(identity=ProcessIdentity("python3.12", None, "terminal", "/opt/homebrew/bin/bash"))
    entry = next(e for e in report.entries if e.kind == "contacts")
    assert entry.fix and "pip install 'hearth-nb[contacts]'" in entry.fix
    assert "System Settings" not in entry.fix
    assert "Contacts: support not installed" in format_permission_report(report)


def _write_plist(agents: Path, label: str, program: str, env_path: str | None = None) -> None:
    data: dict[str, object] = {"Label": label, "ProgramArguments": [program, "--flag"]}
    if env_path:
        data["EnvironmentVariables"] = {"PATH": env_path, "TELEGRAM_TOKEN": "secret-value"}
    agents.mkdir(parents=True, exist_ok=True)
    (agents / f"{label}.plist").write_bytes(plistlib.dumps(data))


def test_responsible_binary_resolves_wrapper_env_shebang(tmp_path: Path) -> None:
    agents, bindir = tmp_path / "LaunchAgents", tmp_path / "brew" / "bin"
    bindir.mkdir(parents=True)
    fake_bash = bindir / "bash"
    fake_bash.write_text("")
    fake_bash.chmod(0o755)
    wrapper = tmp_path / "wrap.sh"
    wrapper.write_text("#!/usr/bin/env bash\necho hi\n")
    _write_plist(agents, "com.hearth.nb-test", str(wrapper), env_path=f"{bindir}:/usr/bin")
    env = {"LAUNCH_JOB_LABEL": "com.hearth.nb-test", "PATH": "/nowhere"}
    got = responsible_binary(env=env, executable="/usr/bin/python3", agents_dir=agents)
    assert got == str(fake_bash)


@pytest.mark.parametrize(
    ("first_line", "expected"),
    [("#!/bin/bash\n", "/bin/bash"), ("#!/usr/bin/env -S FOO=1 bash -e\n", "BASH"), ("echo no shebang\n", None)],
)
def test_shebang_interpreter_variants(tmp_path: Path, first_line: str, expected: str | None) -> None:
    (tmp_path / "bash").write_text("")
    (tmp_path / "bash").chmod(0o755)
    script = tmp_path / "s.sh"
    script.write_text(first_line + "true\n")
    want = str(tmp_path / "bash") if expected == "BASH" else expected
    assert shebang_interpreter(str(script), str(tmp_path)) == want


def test_responsible_binary_direct_python_job_and_fallbacks(tmp_path: Path) -> None:
    agents = tmp_path / "LaunchAgents"
    real_py = tmp_path / "python3.12"
    real_py.write_bytes(b"\xcf\xfa\xed\xfe")
    link = tmp_path / "venv-python"
    link.symlink_to(real_py)
    _write_plist(agents, "com.hearth.nb-test-lane0", str(link))
    lane0 = {"XPC_SERVICE_NAME": "com.hearth.nb-test-lane0"}
    assert responsible_binary(env=lane0, executable="/x", agents_dir=agents) == os.path.realpath(real_py)
    # No plist / traversal label / terminal -> realpath(sys.executable)
    for env in ({"LAUNCH_JOB_LABEL": "missing.job"}, {"LAUNCH_JOB_LABEL": "../evil"}, {}):
        assert responsible_binary(env=env, executable=str(link), agents_dir=agents) == os.path.realpath(real_py)


def test_fix_step_names_responsible_path_without_home_or_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: Path("/Users/someone")))
    assert display_path("/Users/someone/.venv/bin/python3.12") == "~/.venv/bin/python3.12"
    assert display_path("/opt/homebrew/bin/bash") == "/opt/homebrew/bin/bash"
    ident = ProcessIdentity("python3.12", "org.python.python", "launchd agent", "/opt/homebrew/bin/bash")
    report = probe_permissions(identity=ident)
    text = format_permission_report(report)
    assert "responsible binary (grant this): /opt/homebrew/bin/bash" in text
    assert "Add /opt/homebrew/bin/bash in System Settings → Privacy & Security → Calendars" in text
    assert "turn on org.python.python" not in text and "enable org.python.python" not in text
    assert "secret-value" not in text


def test_doctor_payload_includes_responsible_binary(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from hearth_nb import doctor
    from hearth_nb.permission_check import messages

    monkeypatch.setenv(_FLAG, "1")
    monkeypatch.setattr(
        messages, "responsible_binary", lambda: "/opt/homebrew/bin/bash"
    )
    set_permission_probe_backend_for_tests(FakePermissionProbeBackend({"calendars": "denied"}))
    doctor.run_doctor(checks=[doctor._check_mac_permissions])
    payload = json.loads(capsys.readouterr().out)
    assert payload["permissions"]["process"]["responsible_binary"] == "/opt/homebrew/bin/bash"
    cal = next(i for i in payload["permissions"]["items"] if i["kind"] == "calendars")
    assert "Add /opt/homebrew/bin/bash in System Settings" in cal["fix"]
    assert "/opt/homebrew/bin/bash" in payload["checks"][0]["detail"]