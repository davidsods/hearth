"""LaunchAgent plist sync (wrapper ProgramArguments)."""

from __future__ import annotations

import os
import plistlib
from pathlib import Path

from hearth_daemon.launch_agent_sync import (
    build_plist_dict,
    ensure_wrapper,
    sync_launch_agent,
    wrapper_path,
)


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

    def fake_home() -> Path:
        return tmp_path

    monkeypatch.setattr(
        "hearth_daemon.launch_agent_sync.launch_agent_plist_path",
        lambda: plist_file,
    )
    monkeypatch.setattr(
        "hearth_daemon.launch_agent_sync.default_app_support",
        lambda: tmp_path,
    )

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