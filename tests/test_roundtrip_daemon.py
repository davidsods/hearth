from __future__ import annotations

import sys
from pathlib import Path

import pytest

_NB_SRC = Path(__file__).resolve().parents[1] / "hearth-nb" / "src"
if str(_NB_SRC) not in sys.path:
    sys.path.insert(0, str(_NB_SRC))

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


TEST_BOTS = (
    "hearth_test_davidsods_bot",
    "hearth_test_1_davidsods_bot",
    "hearth_test_2_davidsods_bot",
)
IDS_ENV = "HEARTH_ALLOWED_TEST_BOT_IDS"
FAKE_IDS = ",".join(f"{i}:{name}" for i, name in zip((111, 222, 333), TEST_BOTS))


def test_allowlist_is_exactly_the_three_test_bots() -> None:
    assert tuple(roundtrip_daemon.ALLOWED_TEST_BOTS) == TEST_BOTS
    for name in TEST_BOTS:
        assert assert_allowed_roundtrip_bot(name.upper()) == f"@{name}"
    for name in ("@hearth_davidsods_bot", "hearth_test_3_davidsods_bot"):
        with pytest.raises(ValueError, match="only allows"):
            assert_allowed_roundtrip_bot(name)


def test_numeric_id_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(IDS_ENV, FAKE_IDS)
    for bot_id, name in zip((111, 222, 333), TEST_BOTS):
        assert roundtrip_daemon.assert_allowed_test_bot_id(bot_id) == name
    for bad in (999, None, "111", True):
        with pytest.raises(ValueError, match="not an allowed test bot"):
            roundtrip_daemon.assert_allowed_test_bot_id(bad)


def test_numeric_id_allowlist_fails_closed_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(IDS_ENV, raising=False)
    monkeypatch.setattr(roundtrip_daemon, "ALLOWED_TEST_BOTS", dict.fromkeys(TEST_BOTS))
    with pytest.raises(ValueError, match=IDS_ENV):
        roundtrip_daemon.assert_allowed_test_bot_id(111)


def test_hearth_nb_mirror_matches_this_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    """hearth-nb cannot import hearth_daemon, so its copy must not drift."""
    from hearth_nb import test_bot_token as nb

    assert nb.ALLOWED_TEST_BOTS == roundtrip_daemon.ALLOWED_TEST_BOTS
    assert nb.ALLOWED_IDS_ENV_VAR == roundtrip_daemon.ALLOWED_IDS_ENV_VAR
    blank = dict.fromkeys(TEST_BOTS)
    for module in (nb, roundtrip_daemon):
        monkeypatch.setattr(module, "ALLOWED_TEST_BOTS", blank)
        monkeypatch.setenv(IDS_ENV, FAKE_IDS)
        assert module.allowed_test_bot_ids() == dict(zip((111, 222, 333), TEST_BOTS))
        for bad in (
            "999:hearth_davidsods_bot",
            f"x:{TEST_BOTS[0]}",
            f"0:{TEST_BOTS[0]}",
            f"111:{TEST_BOTS[0]},999:{TEST_BOTS[0]}",
            f"111:{TEST_BOTS[0]},111:{TEST_BOTS[1]}",
        ):
            monkeypatch.setenv(IDS_ENV, bad)
            with pytest.raises(ValueError, match="not printed"):
                module.allowed_test_bot_ids()
        # A pinned id in the module config cannot be replaced from the environment.
        monkeypatch.setattr(module, "ALLOWED_TEST_BOTS", {**blank, TEST_BOTS[0]: 111})
        monkeypatch.setenv(IDS_ENV, f"999:{TEST_BOTS[0]}")
        with pytest.raises(ValueError, match="not printed"):
            module.allowed_test_bot_ids()


def test_traces_db_honors_data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "lane-1"))
    for target in ("nb", "old"):
        assert default_traces_db_for_target(target) == tmp_path / "lane-1" / "traces.db"
    monkeypatch.delenv("HEARTH_DATA_DIR")
    state = tmp_path / "home" / ".hearth"
    assert default_traces_db_for_target("nb") == state / "nb-test/data/traces.db"
    assert default_traces_db_for_target("old") == state / "daemon-test/data/traces.db"


def test_labels_switch_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_DATA_DIR", raising=False)
    assert label_for_target("nb") == "com.hearth.nb-test"
    assert peer_label_for_target("nb") == "com.hearth.daemon-test"
    assert default_traces_db_for_target("nb") == Path.home() / ".hearth/nb-test/data/traces.db"


@pytest.mark.real_roundtrip_prepare
def test_env_guard_disables_launchctl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_ROUNDTRIP_NO_LAUNCHCTL", "1")
    monkeypatch.setattr(roundtrip_daemon.sys, "platform", "darwin")
    monkeypatch.setattr(roundtrip_daemon.shutil, "which", lambda _name: "/bin/launchctl")
    assert roundtrip_daemon._launchctl_available() is False
