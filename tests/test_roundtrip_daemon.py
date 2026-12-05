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
    assert default_traces_db_for_target("nb") == Path.home() / ".hearth/nb-test/data/traces.db"