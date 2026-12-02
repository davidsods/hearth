"""Release vs main staleness helpers for install-dev.sh."""

from __future__ import annotations

from pathlib import Path

from hearth_daemon.release_install_check import (
    hearth_app_changes_in_diff,
    should_warn_hearth_app_behind_main,
)


def test_hearth_app_changes_filter():
    paths = ["HearthApp/Hearth/Foo.swift", "src/hearth_daemon/x.py", "HearthApp/README"]
    assert hearth_app_changes_in_diff(paths) == [
        "HearthApp/Hearth/Foo.swift",
        "HearthApp/README",
    ]
    assert should_warn_hearth_app_behind_main(hearth_app_changes_in_diff(paths))


def test_install_script_quit_and_release_hooks():
    root = Path(__file__).resolve().parents[1]
    install = (root / "scripts/install-dev.sh").read_text(encoding="utf-8")
    lifecycle = (root / "scripts/lib/hearth-app-lifecycle.sh").read_text(encoding="utf-8")
    receipt = (root / "scripts/lib/install-receipt.sh").read_text(encoding="utf-8")
    assert "quit_hearth_app_before_replace" in install
    assert "hearth_warn_if_release_app_behind_main" in install
    assert "HEARTH_RELEASE_TAG" in install
    assert "tell application id" in lifecycle
    assert "hearth_warn_if_release_app_behind_main" in receipt