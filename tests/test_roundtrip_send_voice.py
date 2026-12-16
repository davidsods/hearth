"""Hermetic tests for round-trip harness voice-note sends (HEA-254)."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

_REPO = Path(__file__).resolve().parents[1]
for source in (_REPO / "hearth-nb-dev" / "src", _REPO / "hearth-nb" / "src"):
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))

from hearth_nb_dev import telegram_roundtrip as roundtrip  # noqa: E402
from hearth_nb_dev.telegram_roundtrip import (  # noqa: E402
    RoundtripCase,
    TelethonRoundTripClient,
    load_suite,
    repo_root,
)

VOICE_YAML = repo_root() / "evals" / "roundtrip" / "voice.yaml"
CASE_MAP = repo_root() / "nightly" / "case-map.tsv"
FIXTURES = repo_root() / "evals" / "fixtures" / "voice"
TEST_BOT = "@hearth_test_davidsods_bot"
VOICE_REPLIES = [
    ("voice-two-plus-two", "Two plus two is four."),
    ("voice-silence", "I could not make out any speech in that voice note."),
    ("voice-noise", "(I might have misheard — I heard: 'static')\n\nI am not sure what you need."),
]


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


@pytest.mark.parametrize("case_name", [name for name, _ in VOICE_REPLIES])
def test_split_voice_suite_matches_original_case(case_name: str) -> None:
    path = VOICE_YAML.with_name(f"{case_name}.yaml")
    suite = load_suite(path)
    original_case = next(case for case in load_suite(VOICE_YAML).cases if case.name == case_name)
    assert suite.name == case_name
    assert suite.repeats == 1
    assert suite.cases == [original_case]


@pytest.mark.parametrize("name", ["voice", *(name for name, _ in VOICE_REPLIES)])
def test_voice_suite_documents_lane_env(name: str) -> None:
    config = yaml.safe_load(VOICE_YAML.with_name(f"{name}.yaml").read_text(encoding="utf-8"))
    assert config["env"]["HEARTH_NB_VOICE_ENABLED"] == "1"
    assert config["env"]["HEARTH_NB_WHISPER_MODEL"] == "~/.hearth/models/ggml-base.en.bin"


@pytest.mark.parametrize("missing", ["cli", "model"])
def test_voice_preflight_blocks_before_telegram(
    missing: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from hearth_nb.voice import transcribe

    monkeypatch.setattr(
        transcribe, "resolve_whisper_cli",
        lambda: None if missing == "cli" else tmp_path / "whisper-cli",
    )
    monkeypatch.setattr(
        transcribe, "resolve_whisper_model",
        lambda: None if missing == "model" else tmp_path / "ggml-base.en.bin",
    )

    def unexpected(*args, **kwargs):
        pytest.fail("blocked preflight reached daemon, credentials, or Telegram setup")

    monkeypatch.setattr(roundtrip, "prepare_roundtrip_target", unexpected)
    client = SimpleNamespace(connect=unexpected, send_case_and_wait=unexpected)
    suite = load_suite(VOICE_YAML)
    started = time.perf_counter()
    results, code = asyncio.run(roundtrip.run_suite(
        suite, client=client, bot=TEST_BOT, repeats=1, trace_source=None, traces_path=None,
        min_rate=1.0, pause_s=0, trace_wait_s=0,
    ))
    assert time.perf_counter() - started < 5
    assert (results, code) == ([], 4)
    in_process_report = roundtrip.build_report(
        suite=suite, case_results=results, repeats=1, min_rate=1.0, bot=TEST_BOT,
        traces_path=None, started_at=datetime.now(timezone.utc), exit_code=code,
    )

    lane = roundtrip.RoundtripLane(TEST_BOT, suite, tmp_path / "traces.db")
    assert asyncio.run(roundtrip.run_lanes(client, [lane], repeats=1)) == {
        TEST_BOT: ([], 4),
    }

    report_path = tmp_path / "report.json"
    started = time.perf_counter()
    cli_code = roundtrip.execute(
        ["run", "--cases", str(suite.path), "--target", "nb", "--report", str(report_path)],
        client=client, credential_store=SimpleNamespace(load=unexpected),
    )
    assert time.perf_counter() - started < 5
    assert cli_code == 4
    assert "RESULT: BLOCKED needs_whisper" in capsys.readouterr().out
    for report in (in_process_report, json.loads(report_path.read_text(encoding="utf-8"))):
        assert report["status"] == "BLOCKED"
        assert report["reason"] == report["error"] == "needs_whisper"
        assert report["exit_code"] == 4
        assert report["summary"]["attempts"] == 0


@pytest.mark.parametrize(("case_name", "reply"), VOICE_REPLIES)
def test_prepared_voice_suite_reaches_grading(
    case_name: str, reply: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb import settings

    cli = tmp_path / "whisper-cli"
    cli.touch()
    cli.chmod(0o700)
    models = tmp_path / ".hearth" / "models"
    models.mkdir(parents=True)
    (models / "ggml-base.en.bin").touch()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("HEARTH_NB_WHISPER_CLI", raising=False)
    monkeypatch.delenv("HEARTH_NB_WHISPER_MODEL", raising=False)
    monkeypatch.setattr(settings, "get_settings", settings.NbSettings)

    suite = load_suite(VOICE_YAML.with_name(f"{case_name}.yaml"))

    async def send_case_and_wait(bot, case):
        assert bot == TEST_BOT and case == suite.cases[0]
        return roundtrip.InboundReply(reply, latency_s=0.02, sent_at=time.time())

    results, code = asyncio.run(roundtrip.run_suite(
        suite, client=SimpleNamespace(send_case_and_wait=send_case_and_wait),
        bot=TEST_BOT, repeats=1, trace_source=SimpleNamespace(find_trace=lambda *a, **kw: {}),
        traces_path=None, min_rate=1.0, pause_s=0, trace_wait_s=0,
    ))
    assert code == 0
    assert results[0].passes == 1


def test_case_map_links_voice_cases_to_hea57() -> None:
    text = CASE_MAP.read_text(encoding="utf-8").strip().splitlines()
    assert text[0].startswith("suite\tcase\tticket")
    rows = [line.split("\t") for line in text[1:]]
    assert all(row[2] == "HEA-57" and row[0] == "voice" for row in rows)
    suite = load_suite(VOICE_YAML)
    case_names = {case.name for case in suite.cases}
    assert {row[1] for row in rows} == case_names


@pytest.mark.parametrize(("case_name", "reply"), VOICE_REPLIES)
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
