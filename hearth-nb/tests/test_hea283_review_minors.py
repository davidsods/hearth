"""HEA-283: review minors from PRs #432 and #433 (voice "You." boundary, research JSON ambiguity)."""

from __future__ import annotations

import asyncio
import json
import shutil
import struct
import wave
from pathlib import Path

import httpx
import pytest

from hearth_nb.research_models import ResearchPlanOutput
from hearth_nb.research_ollama import _research_json_object, ollama_json_chat
from hearth_nb.voice import telegram_voice
from hearth_nb.voice.telegram_voice import VOICE_EMPTY_TRANSCRIPT_REPLY, prepare_voice_turn
from hearth_nb.voice.transcribe import TranscriptionResult

PLAN_A = {"sub_questions": ["Who publishes the fees?", "What are the rates?", "When do they apply?"]}
PLAN_B = {"sub_questions": ["Which airline is cheapest?", "What is included?", "Are fees refundable?"]}


# --- #432: research JSON parser -------------------------------------------------------------


def test_two_distinct_valid_objects_are_rejected_as_ambiguous() -> None:
    with pytest.raises(ValueError, match="ambiguous"):
        _research_json_object(f"{json.dumps(PLAN_A)}\n{json.dumps(PLAN_B)}", ResearchPlanOutput)


def test_repeated_identical_object_is_not_ambiguous() -> None:
    content = f"```json\n{json.dumps(PLAN_A)}\n```\n{json.dumps(PLAN_A)}"
    assert _research_json_object(content, ResearchPlanOutput) == ResearchPlanOutput(**PLAN_A)


def test_later_invalid_or_schema_objects_do_not_make_reply_ambiguous() -> None:
    content = (
        f"{json.dumps(PLAN_A)}\n{{\"sub_questions\": []}}\n"
        f"{json.dumps(ResearchPlanOutput.model_json_schema())}"
    )
    assert _research_json_object(content, ResearchPlanOutput) == ResearchPlanOutput(**PLAN_A)


def test_object_inside_reasoning_does_not_count_as_second_object() -> None:
    content = f"<think>{json.dumps(PLAN_B)}</think>\n{json.dumps(PLAN_A)}"
    assert _research_json_object(content, ResearchPlanOutput) == ResearchPlanOutput(**PLAN_A)


def test_objects_differing_only_in_extra_fields_are_ambiguous() -> None:
    first = {**PLAN_A, "notes": "draft"}
    with pytest.raises(ValueError, match="ambiguous"):
        _research_json_object(f"{json.dumps(first)}\n{json.dumps(PLAN_A)}", ResearchPlanOutput)


@pytest.mark.parametrize("trailer", ["See [source].", "Citations: [1]"])
def test_trailing_bracketed_prose_keeps_the_answer(trailer: str) -> None:
    content = f"{json.dumps(PLAN_A)}\n{trailer}"
    assert _research_json_object(content, ResearchPlanOutput) == ResearchPlanOutput(**PLAN_A)


@pytest.mark.parametrize("trailer", ["See [source].", "Citations: [1]"])
def test_second_object_after_bracketed_prose_is_still_ambiguous(trailer: str) -> None:
    content = f"{json.dumps(PLAN_A)}\n{trailer}\n{json.dumps(PLAN_B)}"
    with pytest.raises(ValueError, match="ambiguous"):
        _research_json_object(content, ResearchPlanOutput)


def test_extra_fields_true_and_one_are_distinct_json_values() -> None:
    first = json.dumps({**PLAN_A, "notes": True})
    second = json.dumps({**PLAN_A, "notes": 1})
    with pytest.raises(ValueError, match="ambiguous"):
        _research_json_object(f"{first}\n{second}", ResearchPlanOutput)


def test_trailing_array_with_braces_in_strings_is_not_scanned_inside() -> None:
    content = json.dumps(PLAN_A) + chr(10) + '["Use {} as a placeholder"]'
    assert _research_json_object(content, ResearchPlanOutput) == ResearchPlanOutput(**PLAN_A)


def test_trailing_array_does_not_hide_later_distinct_object() -> None:
    content = json.dumps(PLAN_A) + chr(10) + '["x"]' + chr(10) + json.dumps(PLAN_B)
    with pytest.raises(ValueError, match="ambiguous"):
        _research_json_object(content, ResearchPlanOutput)


def test_trailing_status_object_does_not_clobber_extracted_facts() -> None:
    from hearth_nb.research_models import FactExtractionOutput, SourcedFact

    facts = FactExtractionOutput(
        facts=[SourcedFact(claim="The fee is $25.", source_url="https://example.com/fees")]
    )
    content = facts.model_dump_json() + chr(10) + '{"status": "done"}'
    assert _research_json_object(content, FactExtractionOutput) == facts


def test_second_facts_object_with_declared_key_is_still_ambiguous() -> None:
    from hearth_nb.research_models import FactExtractionOutput

    content = '{"facts": []}\n{"facts": [{"claim": "A fee.", "source_url": "https://example.com"}]}'
    with pytest.raises(ValueError, match="ambiguous"):
        _research_json_object(content, FactExtractionOutput)


def test_second_ogg_decode_failure_keeps_you(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.voice.transcribe import VoiceConversionFailed

    def fail(*args, **kwargs):
        raise VoiceConversionFailed("second decode failed")

    monkeypatch.setattr(telegram_voice, "convert_to_whisper_wav", fail)
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"ogg")
    assert _prepare(audio, "You.", None) == (
        "You.",
        {"inbound_voice": True, "voice_low_confidence": True},
        None,
    )

def test_leading_array_is_still_rejected() -> None:
    with pytest.raises(ValueError, match="array"):
        _research_json_object(f"[{json.dumps(PLAN_A)}]", ResearchPlanOutput)


def test_ambiguous_reply_makes_chat_return_none() -> None:
    reply = f"{json.dumps(PLAN_A)}\n{json.dumps(PLAN_B)}"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"content": reply}})

    from types import SimpleNamespace

    settings = SimpleNamespace(
        ollama_base_url="http://127.0.0.1:11434/v1/", ollama_model="test", ollama_num_ctx=32768
    )

    async def call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ollama_json_chat(
                settings,
                system="Plan.",
                user="Research.",
                schema=ResearchPlanOutput.model_json_schema(),
                model_cls=ResearchPlanOutput,
                client=client,
            )

    assert asyncio.run(call()) is None


# --- #433: bare "You" silence hallucination vs genuine "You." -------------------------------


def _write_wav(path: Path, amplitude: int, *, width: int = 2, channels: int = 1) -> Path:
    frames = 16000  # 1 second
    samples = [amplitude if i % 2 else -amplitude for i in range(frames * channels)]
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(16000)
        if width == 1:
            wav.writeframes(bytes(max(0, min(255, s // 256 + 128)) for s in samples))
        else:
            wav.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


class _FakeTranscriber:
    def __init__(self, text: str, confidence: float | None) -> None:
        self.result = TranscriptionResult(text, confidence)

    async def transcribe_file(self, path: Path) -> TranscriptionResult:
        return self.result


def _prepare(path: Path, text: str, confidence: float | None):
    return asyncio.run(
        prepare_voice_turn(
            None,  # settings are unused once a transcriber is supplied
            download_path=path,
            duration_sec=1,
            declared_bytes=None,
            transcriber=_FakeTranscriber(text, confidence),
        )
    )


@pytest.mark.parametrize("text", ["You.", "you", "You!"])
def test_unscored_bare_you_on_audible_audio_is_kept_as_low_confidence(tmp_path: Path, text: str) -> None:
    audio = _write_wav(tmp_path / "you.wav", 8000)
    assert _prepare(audio, text, None) == (
        text,
        {"inbound_voice": True, "voice_low_confidence": True},
        None,
    )


@pytest.mark.parametrize(("width", "channels"), [(1, 1), (2, 1), (2, 2)])
def test_unscored_bare_you_audible_across_wav_formats(tmp_path: Path, width: int, channels: int) -> None:
    audio = _write_wav(tmp_path / "you.wav", 8000, width=width, channels=channels)
    text, meta, reply = _prepare(audio, "You.", None)
    assert (text, reply) == ("You.", None)
    assert meta["voice_low_confidence"] is True


@pytest.mark.parametrize(("width", "channels"), [(1, 1), (2, 1), (2, 2)])
def test_unscored_bare_you_on_silent_audio_is_no_speech(tmp_path: Path, width: int, channels: int) -> None:
    audio = _write_wav(tmp_path / "silence.wav", 0, width=width, channels=channels)
    assert _prepare(audio, "You.", None) == (None, {}, VOICE_EMPTY_TRANSCRIPT_REPLY)


def test_near_silent_audio_below_threshold_is_no_speech(tmp_path: Path) -> None:
    audio = _write_wav(tmp_path / "quiet.wav", telegram_voice.SILENCE_PEAK_AMPLITUDE - 1)
    assert _prepare(audio, "You", None) == (None, {}, VOICE_EMPTY_TRANSCRIPT_REPLY)
    audio = _write_wav(tmp_path / "edge.wav", telegram_voice.SILENCE_PEAK_AMPLITUDE)
    assert _prepare(audio, "You", None)[0] == "You"


def test_low_confidence_bare_you_follows_audio_level(tmp_path: Path) -> None:
    audible = _write_wav(tmp_path / "you.wav", 8000)
    silent = _write_wav(tmp_path / "silence.wav", 0)
    assert _prepare(audible, "You.", 0.3) == (
        "You.",
        {"inbound_voice": True, "voice_low_confidence": True, "voice_heard_for_note": "You."},
        None,
    )
    assert _prepare(silent, "You.", 0.3) == (None, {}, VOICE_EMPTY_TRANSCRIPT_REPLY)


def test_unmeasurable_audio_fails_open_and_keeps_unscored_bare_you(tmp_path: Path) -> None:
    audio = tmp_path / "broken.wav"
    audio.write_bytes(b"not audio")
    assert _prepare(audio, "You.", None) == (
        "You.",
        {"inbound_voice": True, "voice_low_confidence": True},
        None,
    )


def test_confident_bare_you_is_kept_even_on_silence(tmp_path: Path) -> None:
    audio = _write_wav(tmp_path / "silence.wav", 0)
    assert _prepare(audio, "You.", 0.95) == ("You.", {"inbound_voice": True}, None)


def _ogg_decodable() -> bool:
    import tempfile

    from hearth_nb.voice.transcribe import convert_to_whisper_wav

    try:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "noise.ogg"
            shutil.copy(FIXTURES / "noise.ogg", src)
            _, converted = convert_to_whisper_wav(src)
            if converted is not None:
                converted.unlink(missing_ok=True)
        return True
    except Exception:
        return False


FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures" / "voice"


@pytest.mark.skipif(
    not _ogg_decodable(), reason="no decoder can open the OGG voice fixtures"
)
@pytest.mark.parametrize(("fixture", "kept"), [("silence.ogg", False), ("noise.ogg", True)])
def test_ogg_fixture_audio_level(tmp_path: Path, fixture: str, kept: bool) -> None:
    audio = tmp_path / fixture
    shutil.copy(FIXTURES / fixture, audio)
    text, _, reply = _prepare(audio, "You", None)
    if kept:
        assert (text, reply) == ("You", None)
    else:
        assert (text, reply) == (None, VOICE_EMPTY_TRANSCRIPT_REPLY)
    assert not list(tmp_path.glob("*.whisper.wav")), "converted temp wav left behind"
