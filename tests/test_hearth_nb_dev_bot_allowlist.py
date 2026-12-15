from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for extra in (REPO / "hearth-nb" / "src", REPO / "hearth-nb-dev" / "src"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from hearth_nb import test_bot_token as nb_tokens
from hearth_nb_dev import test_bot_allowlist as allow

EXTRA = tuple(f"hearth_test_{n}_davidsods_bot" for n in range(3, 10))


def test_harness_accepts_every_hearth_nb_test_bot() -> None:
    for name in nb_tokens.ALLOWED_TEST_BOTS:
        assert allow.assert_allowed_roundtrip_bot("@" + name.upper()) == "@" + name
    for name in EXTRA:
        assert allow.assert_allowed_roundtrip_bot(name) == "@" + name


def test_other_names_are_still_refused() -> None:
    for name in ("@hearth_davidsods_bot", "@hearth_test_10_davidsods_bot", "@hearth_test_x_davidsods_bot"):
        with pytest.raises(ValueError, match="only allows"):
            allow.assert_allowed_roundtrip_bot(name)


def test_ids_stay_refused_until_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_ALLOWED_TEST_BOT_IDS", raising=False)
    with pytest.raises(ValueError, match="not an allowed test bot"):
        allow.assert_allowed_test_bot_id(999, EXTRA[0])
    monkeypatch.setenv("HEARTH_ALLOWED_TEST_BOT_IDS", f"999:{EXTRA[0]}")
    assert allow.assert_allowed_test_bot_id(999, EXTRA[0]) == EXTRA[0]
    with pytest.raises(ValueError, match="does not match"):
        allow.assert_allowed_test_bot_id(999, "hearth_test_davidsods_bot")
    with pytest.raises(ValueError, match="not an allowed test bot"):
        allow.assert_allowed_test_bot_id(998, EXTRA[0])
