from __future__ import annotations

from pathlib import Path

import pytest

from hearth_daemon.roundtrip_daemon import (
    ALLOWED_TEST_BOT_USERNAME,
    assert_allowed_roundtrip_bot,
    default_traces_db_for_target,
    label_for_target,
    normalize_target,
    peer_label_for_target,
)
from hearth_daemon import roundtrip_daemon


def test_normalize_target() -> None:
    assert normalize_target("nb") == "nb"
    assert normalize_target("OLD") == "old"
    with pytest.raises(ValueError):
        normalize_target("production")


def test_assert_allowed_roundtrip_bot() -> None:
    assert assert_allowed_roundtrip_bot("") == f"@{ALLOWED_TEST_BOT_USERNAME}"
    assert assert_allowed_roundtrip_bot("@hearth_test_davidsods_bot") == f"@{ALLOWED_TEST_BOT_USERNAME}"
    with pytest.raises(ValueError, match="only allows"):
        assert_allowed_roundtrip_bot("@SomeOtherBot")


def test_labels_switch_peer() -> None:
    assert label_for_target("nb") == "com.hearth.nb-test"
    assert peer_label_for_target("nb") == "com.hearth.daemon-test"
    assert default_traces_db_for_target("nb") == Path.home() / ".hearth/nb-test/traces.db"
    assert default_traces_db_for_target("old") == Path.home() / ".hearth/daemon-test/data/traces.db"


@pytest.mark.real_roundtrip_prepare
def test_env_guard_disables_launchctl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_ROUNDTRIP_NO_LAUNCHCTL", "1")
    monkeypatch.setattr(roundtrip_daemon.sys, "platform", "darwin")
    monkeypatch.setattr(roundtrip_daemon.shutil, "which", lambda _name: "/bin/launchctl")
    assert roundtrip_daemon._launchctl_available() is False
