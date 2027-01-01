"""Run the synthetic HEA-769 export journey without the model or chat runner."""

import asyncio
from pathlib import Path

import pytest
import yaml

from hearth_nb import data_export
from hearth_nb_dev.eval.data_export_fixture import use_data_export_eval_fixture


def test_chosen_folder_export_is_private_and_preserves_previous_export(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    dataset = Path(__file__).resolve().parents[2] / "evals/features/hea769-mac-export-data.yaml"
    [case] = yaml.safe_load(dataset.read_text(encoding="utf-8"))["cases"]
    with use_data_export_eval_fixture(case["metadata"]) as replay:
        asyncio.run(replay(None, None, "769"))


def test_existing_file_is_rejected_before_collecting_export_data(monkeypatch, tmp_path):
    destination = tmp_path / "existing.txt"
    destination.write_bytes(b"keep this file")

    def unexpected_collect(*args, **kwargs):
        pytest.fail("an invalid destination must be rejected before reading export data")

    monkeypatch.setattr(data_export, "collect", unexpected_collect)
    with pytest.raises(NotADirectoryError) as error:
        data_export.save_export_to_folder(
            tmp_path / "hearth", chat_id="769", user_id="769", library="mac:769", destination=destination,
        )

    assert Path(error.value.filename) == destination
    assert destination.read_bytes() == b"keep this file"
    assert list(tmp_path.iterdir()) == [destination]
