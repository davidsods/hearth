"""HEA-79: deterministic math, units, dates, and time zones. No model, no disk."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from hearth_daemon.everyday import _registry, resolve_everyday

NOW = datetime(2026, 12, 3, 15, 0, tzinfo=ZoneInfo("America/Los_Angeles"))


def _reply(prompt: str):
    return resolve_everyday(prompt, now=NOW)


def test_arithmetic_and_decimal_and_percent() -> None:
    assert _reply("What is 17 * 23?").reply == "17 * 23 = 391"
    assert _reply("what is 0.1 + 0.2").reply == "0.1 + 0.2 = 0.3"
    assert _reply("what's 15% of 80").reply == "15% of 80 = 12"
    word = _reply("what is 17 times 23")
    symbol = _reply("What is 17 * 23?")
    assert word is not None and symbol is not None
    assert word.reply == symbol.reply


def test_malformed_and_divide_by_zero_do_not_invent_a_number() -> None:
    incomplete = _reply("What is 2 +")
    assert incomplete is not None and incomplete.ok is False
    assert incomplete.reason == "incomplete_expression"
    assert "=" not in incomplete.reply
    assert "can't compute" in incomplete.reply
    zero = _reply("what is 1/0")
    assert zero is not None and zero.ok is False
    assert zero.reason == "division_by_zero"
    assert "=" not in zero.reply
    huge = _reply("what is 9**9**9")
    assert huge is not None and huge.ok is False
    assert huge.reason == "exponent_too_large"
    assert "=" not in huge.reply


def test_functions_and_names_are_refused() -> None:
    imported = _reply("what is __import__('os') + 1")
    assert imported is not None and imported.ok is False
    assert "=" not in imported.reply
    absolute = _reply("calculate abs(1)")
    assert absolute is not None and absolute.ok is False
    assert "=" not in absolute.reply


def test_units_and_temperature() -> None:
    assert _reply("Convert 5 km to miles").reply == "5 km = 3.10686 mi"
    assert _reply("convert 72 F to C").reply == "72 °F = 22.2222 °C"
    unknown = _reply("convert 5 smoots to meters")
    assert unknown is not None and unknown.ok is False
    assert unknown.reason == "unknown_unit"
    assert "=" not in unknown.reply
    assert _registry().cache_folder is None


def test_dates_and_ambiguous_numeric() -> None:
    named = _reply("What day is 12 March 2026?")
    assert named is not None and named.reply == "12 March 2026 is a Thursday."
    ambiguous = _reply("What day is 3/4/2026?")
    assert ambiguous is not None and ambiguous.ok is False
    assert ambiguous.reason == "ambiguous_date"
    assert "Which date" in ambiguous.reply
    assert "is a " not in ambiguous.reply


def test_time_zones_dst_and_ambiguous_abbreviation() -> None:
    converted = _reply("What time is 3pm PT on 2 July 2026 in London?")
    assert converted is not None and converted.ok
    assert "11:00 PM" in converted.reply
    assert "America/Los_Angeles" in converted.reply
    assert "Europe/London" in converted.reply
    gap = _reply("What time is 2:30am ET on 8 March 2026 in London?")
    assert gap is not None and gap.reason == "nonexistent_local_time"
    assert "does not exist" in gap.reply
    assert "America/New_York" in gap.reply
    fold = _reply("What time is 1:30am ET on 1 November 2026 in London?")
    assert fold is not None and fold.reason == "ambiguous_local_time"
    assert "Which did you mean?" in fold.reply
    ist = _reply("What time is 3pm IST on 2 July 2026 in London?")
    assert ist is not None and ist.reason == "ambiguous_zone"
    assert "Asia/Kolkata" in ist.reply


def test_leaves_other_intents_to_the_agent() -> None:
    assert _reply("What is the capital of France?") is None
    assert _reply("What is on my calendar tomorrow?") is None
    assert _reply("remember that my timezone is UTC") is None
    assert _reply("Hello!") is None


def test_resolve_is_idempotent() -> None:
    first = _reply("What is 17 * 23?")
    second = _reply("What is 17 * 23?")
    assert first == second
