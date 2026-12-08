"""LaunchAgent plist sync (wrapper ProgramArguments)."""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path

from hearth_daemon.launch_agent_sync import (
    _program_path_from_print,
    build_plist_dict,
    ensure_wrapper,
    program_is_wrapper,
    sync_launch_agent,
    wrapper_path,
)
from hearth_daemon import launch_agent_sync as las


def test_build_plist_uses_wrapper_only(tmp_path: Path) -> None:
    plist = build_plist_dict(tmp_path)
    assert plist["Label"] == "com.hearth.daemon"
    assert plist["ProgramArguments"] == [str(wrapper_path(tmp_path))]
    assert "com.hearth.app" in plist["AssociatedBundleIdentifiers"]


def test_sync_writes_wrapper_and_plist(tmp_path: Path, monkeypatch) -> None:
    venv_py = tmp_path / "venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\ntrue\n")
    venv_py.chmod(0o755)
    plist_home = tmp_path / "LaunchAgents"
    plist_home.mkdir(parents=True)
    plist_file = plist_home / "com.hearth.daemon.plist"

    monkeypatch.setattr(las, "launch_agent_plist_path", lambda: plist_file)
    monkeypatch.setattr(las, "default_app_support", lambda: tmp_path)

    status, changed = sync_launch_agent(app_support=tmp_path, load_if_needed=False)
    assert status == "ok"
    assert changed is True
    wrap = wrapper_path(tmp_path)
    assert wrap.is_file() and os.access(wrap, os.X_OK)
    data = plistlib.loads(plist_file.read_bytes())
    assert data["ProgramArguments"] == [str(wrap)]


def test_sync_skips_without_venv(tmp_path: Path) -> None:
    status, changed = sync_launch_agent(app_support=tmp_path, load_if_needed=False)
    assert status == "skipped_no_venv"
    assert changed is False


def test_program_is_wrapper_samefile(tmp_path: Path) -> None:
    wrap = tmp_path / "bin" / "hearth-daemon-launch"
    wrap.parent.mkdir(parents=True)
    wrap.write_text("#!/bin/sh")
    wrap.chmod(0o755)
    assert program_is_wrapper(str(wrap), wrap)


def test_launchctl_program_path_parses_print() -> None:
    sample = "state = running\nprogram = /tmp/hearth-daemon-launch\n"
    assert _program_path_from_print(sample) == "/tmp/hearth-daemon-launch"


def test_reload_launch_agent_enables_before_bootstrap(monkeypatch, tmp_path: Path) -> None:
    plist = tmp_path / "job.plist"
    plist.write_text("<?xml version='1.0'?><plist/>")
    wrap = tmp_path / "wrap"
    wrap.write_text("#!/bin/sh")
    calls: list[str] = []

    monkeypatch.setattr(las, "launchctl_job_registered", lambda uid=None: True)
    monkeypatch.setattr(las, "bootout_launch_agent", lambda uid=None: calls.append("bootout"))
    monkeypatch.setattr(las, "wait_for_job_gone", lambda uid=None: calls.append("wait"))
    monkeypatch.setattr(las, "enable_launch_agent", lambda uid=None: calls.append("enable"))
    monkeypatch.setattr(
        las,
        "bootstrap_launch_agent_with_retry",
        lambda _p, uid=None, sleep_fn=None: calls.append("bootstrap"),
    )

    las.reload_launch_agent_job(plist, wrap, sleep_fn=lambda _s: None)
    assert calls == ["bootout", "wait", "enable", "bootstrap"]


def test_bootstrap_retries_io_error_then_succeeds(monkeypatch, tmp_path: Path) -> None:
    plist = tmp_path / "job.plist"
    plist.write_text("<?xml version='1.0'?><plist/>")
    calls: list[int] = []

    def fake_bootstrap(_plist: Path, _uid=None) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(
                5,
                "bootstrap",
                stderr="Bootstrap failed: 5: Input/output error",
            )

    monkeypatch.setattr(las, "bootstrap_launch_agent", fake_bootstrap)
    err = las.bootstrap_launch_agent_with_retry(plist, sleep_fn=lambda _s: None)
    assert err is None
    assert len(calls) == 2


def test_sync_bootstraps_when_loaded_program_is_stale(monkeypatch, tmp_path: Path) -> None:
    venv_py = tmp_path / "venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\ntrue\n")
    venv_py.chmod(0o755)
    plist = tmp_path / "LaunchAgents" / "com.hearth.daemon.plist"
    plist.parent.mkdir(parents=True)
    wrap = ensure_wrapper(tmp_path)
    plist.write_bytes(plistlib.dumps(build_plist_dict(tmp_path), fmt=plistlib.FMT_XML))
    calls: list[str] = []
    programs = [str(tmp_path / "venv/bin/python"), str(wrap)]

    def fake_program(_uid=None):
        return programs[0] if len(programs) == 2 else programs[-1]

    def fake_bootstrap(_p, _uid=None):
        calls.append("bootstrap")
        programs.pop(0)

    monkeypatch.setattr(las, "launch_agent_plist_path", lambda: plist)
    monkeypatch.setattr(las, "default_app_support", lambda: tmp_path)
    monkeypatch.setattr(las, "launchctl_job_registered", lambda uid=None: True)

    def fake_reload(_plist, _wrap, uid=None, sleep_fn=None):
        calls.append("bootout")
        calls.append("bootstrap")
        programs.pop(0)

    monkeypatch.setattr(las, "launchctl_program_path", fake_program)
    monkeypatch.setattr(las, "reload_launch_agent_job", fake_reload)

    status, changed = sync_launch_agent(app_support=tmp_path, load_if_needed=True)
    assert status == "ok"
    assert changed is False
    assert calls == ["bootout", "bootstrap"]


def test_sync_ok_when_bootstrap_errors_but_program_correct(monkeypatch, tmp_path: Path) -> None:
    venv_py = tmp_path / "venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\ntrue\n")
    venv_py.chmod(0o755)
    plist = tmp_path / "LaunchAgents" / "com.hearth.daemon.plist"
    plist.parent.mkdir(parents=True)
    wrap = ensure_wrapper(tmp_path)
    plist.write_bytes(plistlib.dumps(build_plist_dict(tmp_path), fmt=plistlib.FMT_XML))

    monkeypatch.setattr(las, "launch_agent_plist_path", lambda: plist)
    monkeypatch.setattr(las, "default_app_support", lambda: tmp_path)
    monkeypatch.setattr(las, "launchctl_job_registered", lambda uid=None: True)
    monkeypatch.setattr(las, "launchctl_program_path", lambda uid=None: str(wrap))
    io_err = subprocess.CalledProcessError(5, "bootstrap", stderr="Bootstrap failed: 5: Input/output error")
    monkeypatch.setattr(las, "reload_launch_agent_job", lambda *a, **k: io_err)

    status, changed = sync_launch_agent(app_support=tmp_path, load_if_needed=True)
    assert status == "ok"
    assert changed is False


def test_sync_noop_when_unchanged_and_wrapper_loaded(monkeypatch, tmp_path: Path) -> None:
    venv_py = tmp_path / "venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\ntrue\n")
    venv_py.chmod(0o755)
    plist = tmp_path / "LaunchAgents" / "com.hearth.daemon.plist"
    plist.parent.mkdir(parents=True)
    wrap = ensure_wrapper(tmp_path)
    plist.write_bytes(plistlib.dumps(build_plist_dict(tmp_path), fmt=plistlib.FMT_XML))
    calls: list[str] = []

    monkeypatch.setattr(las, "launch_agent_plist_path", lambda: plist)
    monkeypatch.setattr(las, "default_app_support", lambda: tmp_path)
    monkeypatch.setattr(las, "launchctl_job_registered", lambda uid=None: True)
    monkeypatch.setattr(las, "launchctl_program_path", lambda uid=None: str(wrap))
    monkeypatch.setattr(las, "bootout_launch_agent", lambda uid=None: calls.append("bootout"))
    monkeypatch.setattr(
        las,
        "bootstrap_launch_agent",
        lambda p, uid=None: calls.append("bootstrap"),
    )

    status, changed = sync_launch_agent(app_support=tmp_path, load_if_needed=True)
    assert status == "ok"
    assert changed is False
    assert calls == []