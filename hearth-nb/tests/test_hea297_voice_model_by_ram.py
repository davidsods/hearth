"""HEA-297: voice model tiers, explicit overrides, and missing-model fallback."""

from pathlib import Path

import pytest

from hearth_nb.voice import transcribe

BASE = "ggml-base.en.bin"
SMALL = "ggml-small.en.bin"


@pytest.fixture
def models(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_WHISPER_MODEL", "")
    directory = tmp_path / ".hearth" / "models"
    directory.mkdir(parents=True)
    return directory


@pytest.mark.parametrize(
    ("ram_gib", "expected"),
    [(0, BASE), (8, BASE), (16, BASE), (23, BASE), (24, SMALL), (48, SMALL)],
)
def test_selects_model_by_ram(monkeypatch, models, ram_gib, expected):
    (models / BASE).touch()
    (models / SMALL).touch()
    monkeypatch.setattr(transcribe, "detect_physical_ram_gib", lambda: ram_gib)

    assert transcribe.whisper_model_name_for_ram(ram_gib) == expected
    assert transcribe.resolve_whisper_model() == models / expected


def test_explicit_override_wins(monkeypatch, models):
    (models / SMALL).touch()
    override = models / "custom.bin"
    monkeypatch.setenv("HEARTH_NB_WHISPER_MODEL", " ~/.hearth/models/custom.bin ")
    monkeypatch.setattr(transcribe, "detect_physical_ram_gib", lambda: pytest.fail("RAM probed for an override"))

    assert transcribe.resolve_whisper_model() is None
    override.touch()
    assert transcribe.resolve_whisper_model() == override


@pytest.mark.parametrize(("ram_gib", "available"), [(16, SMALL), (24, BASE)])
def test_falls_back_to_other_model(monkeypatch, models, ram_gib, available):
    monkeypatch.setattr(transcribe, "detect_physical_ram_gib", lambda: ram_gib)
    assert transcribe.resolve_whisper_model() is None

    (models / available).touch()
    assert transcribe.resolve_whisper_model() == models / available
