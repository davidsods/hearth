"""HEA-57 voice conversion eval twins."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from hearth_nb.app import HearthSettings
from hearth_nb.voice.telegram_voice import prepare_voice_turn
from hearth_nb_dev.eval.voice_fixture import apply_voice_eval_fixture, clear_voice_eval_fixture

_REPO = Path(__file__).resolve().parents[2]
_CASES = yaml.safe_load((_REPO / "evals/features/hea57-voice-convert.yaml").read_text())["cases"]
_FIXTURE = _REPO / "evals/fixtures/voice/silence.ogg"


def _settings(tmp_path: Path) -> HearthSettings:
    return HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="m",
        ollama_num_ctx=4096,
        ollama_api_key="k",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
        intent_router_mode="deterministic",
        tracing_enabled=False,
    )


@pytest.fixture(autouse=True)
def _clear_voice_fixture() -> None:
    clear_voice_eval_fixture()
    yield
    clear_voice_eval_fixture()


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_twin(case: dict, tmp_path: Path) -> None:
    meta = case["metadata"]
    assert apply_voice_eval_fixture(meta, work_dir=tmp_path)
    _, _, reply = asyncio.run(
        prepare_voice_turn(
            _settings(tmp_path),
            download_path=_FIXTURE,
            duration_sec=2,
            declared_bytes=_FIXTURE.stat().st_size,
        )
    )
    assert reply
    spec = case["evaluators"][0]["HearthBehaviorCheck"]
    for needle in spec.get("require_substrings", []):
        assert needle in reply
    for forbidden in spec.get("forbid_substrings", []):
        assert forbidden not in reply