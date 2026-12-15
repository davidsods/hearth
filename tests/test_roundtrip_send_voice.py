"""Hermetic tests for round-trip harness voice-note sends (HEA-254)."""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[1]
_NB_DEV_SRC = _REPO / "hearth-nb-dev" / "src"
if str(_NB_DEV_SRC) not in sys.path:
    sys.path.insert(0, str(_NB_DEV_SRC))

from hearth_nb_dev.telegram_roundtrip import (  # noqa: E402
    RoundtripCase,
    TelethonRoundTripClient,
    load_suite,
    repo_root,
)

VOICE_YAML = repo_root() / "evals" / "roundtrip" / "voice.yaml"
CASE_MAP = repo_root() / "nightly" / "case-map.tsv"
FIXTURES = repo_root() / "evals" / "fixtures" / "voice"
_NB_SRC = _REPO / "hearth-nb" / "src"
if str(_NB_SRC) not in sys.path:
    sys.path.insert(0, str(_NB_SRC))


def _case_pattern(name: str) -> re.Pattern[str]:
    case = next(c for c in load_suite(VOICE_YAML).cases if c.name == name)
    assert case.expect_regex is not None
    return re.compile(case.expect_regex)


def test_voice_suite_loads_and_fixtures_exist() -> None:
    suite = load_suite(VOICE_YAML)
    assert suite.name == "voice"
    names = {case.name for case in suite.cases}
    assert names == {"voice-two-plus-two", "voice-silence", "voice-noise"}
    for case in suite.cases:
        assert case.sends_voice and case.voice_path is not None
        assert case.voice_path.is_file()
    clear = next(c for c in suite.cases if c.name == "voice-two-plus-two")
    # everyday math helper may answer; tools are allowed, trace still required
    assert clear.require_trace and not clear.expect_no_tools


def test_case_map_links_voice_cases_to_hea57() -> None:
    text = CASE_MAP.read_text(encoding="utf-8").strip().splitlines()
    assert text[0].startswith("suite\tcase\tticket")
    rows = [line.split("\t") for line in text[1:]]
    assert all(row[2] == "HEA-57" and row[0] == "voice" for row in rows)
    suite = load_suite(VOICE_YAML)
    case_names = {case.name for case in suite.cases}
    assert {row[1] for row in rows} == case_names


@pytest.mark.parametrize(
    ("case_name", "reply"),
    [
        ("voice-two-plus-two", "Two plus two is four."),
        ("voice-silence", "I could not make out any speech in that voice note."),
        ("voice-noise", "(I might have misheard — I heard: 'static')\n\nI am not sure what you need."),
    ],
)
def test_send_voice_and_wait_uses_telethon_voice_note(
    case_name: str, reply: str
) -> None:
    case = next(c for c in load_suite(VOICE_YAML).cases if c.name == case_name)

    class Raw:
        def __init__(self) -> None:
            self.voices: list[str] = []
            self.messages: list[SimpleNamespace] = []

        async def get_entity(self, bot: str) -> SimpleNamespace:
            return SimpleNamespace(id=4242, username=bot.lstrip("@"))

        async def get_messages(self, _entity: object, limit: int = 1) -> list[SimpleNamespace]:
            return list(reversed(self.messages))[:limit]

        async def send_file(
            self, _entity: object, path: str, *, voice_note: bool = False
        ) -> SimpleNamespace:
            assert voice_note is True
            self.voices.append(path)
            mid = len(self.messages) + 1
            self.messages.append(SimpleNamespace(id=mid, out=True, message=""))
            bot_id = mid + 1
            self.messages.append(
                SimpleNamespace(id=bot_id, out=False, message=reply, sender_id=4242)
            )
            return SimpleNamespace(id=mid)

    raw = Raw()
    client = TelethonRoundTripClient(raw, poll_s=0.01)
    got = asyncio.run(client.send_case_and_wait("@hearth_test_davidsods_bot", case))
    assert got.text == reply
    assert raw.voices == [str(case.voice_path)]


def test_parse_rejects_document_and_voice(tmp_path: Path) -> None:
    path = tmp_path / "bad-voice-doc.yaml"
    path.write_text(
        "name: bad\ncases:\n  - name: both\n    message: hi\n    document: x\n    voice: y\n"
        "    expect_regex: .\n    max_latency_s: 1\n",
        encoding="utf-8",
    )
    try:
        with pytest.raises(Exception) as exc:
            load_suite(path)
        assert "both a document and a voice" in str(exc.value)
    finally:
        path.unlink(missing_ok=True)


def test_scripted_client_records_voice_sends() -> None:
    case = RoundtripCase(
        name="v",
        message="",
        expect_regex=".",
        max_latency_s=1,
        voice_path=FIXTURES / "silence.ogg",
    )

    class Client:
        voices: list[str] = []

        async def send_case_and_wait(self, bot: str, sent: RoundtripCase) -> object:
            del bot
            assert sent.sends_voice
            Client.voices.append(str(sent.voice_path))
            from hearth_nb_dev.telegram_roundtrip import InboundReply
            import time

            return InboundReply(text="ok", latency_s=0.01, sent_at=time.time())

    asyncio.run(Client().send_case_and_wait("@hearth_test_davidsods_bot", case))
    assert Client.voices == [str(case.voice_path)]


def test_voice_regex_accepts_and_rejects_product_replies() -> None:
    from hearth_nb.voice.telegram_voice import (  # noqa: PLC0415
        VOICE_EMPTY_TRANSCRIPT_REPLY,
        low_confidence_prefix,
    )

    clear = _case_pattern("voice-two-plus-two")
    silence = _case_pattern("voice-silence")
    noise = _case_pattern("voice-noise")

    misheard_math = (
        low_confidence_prefix("what's two plus two")
        + "Two plus two is four."
    )
    honest_noise = (
        low_confidence_prefix("static")
        + "I am not sure what you need."
    )
    invented_math = "Two plus two is four."
    two_plus_two_then_four = "2 plus 2 ... 4"

    assert clear.search("Two plus two is four.")
    assert clear.search(misheard_math)
    assert not clear.search("fourteen")
    assert not clear.search("4")
    assert not clear.search("Two plus two is fourteen.")

    assert silence.search(VOICE_EMPTY_TRANSCRIPT_REPLY)
    assert not silence.search(invented_math)
    assert not silence.search(two_plus_two_then_four)

    assert noise.search(honest_noise)
    assert not noise.search(invented_math)
    assert not noise.search(two_plus_two_then_four)