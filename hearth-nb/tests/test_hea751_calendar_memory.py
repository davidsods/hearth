"""Calendar memory confirmations and selective deletion on a synthetic notebook."""

import asyncio
from pathlib import Path

import yaml

from hearth_nb.app import load_settings
from hearth_nb_dev.eval.mac_checks_fixture import replay_first_calendar


def test_calendar_confirmations_allow_selective_forget(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_EVAL_HERMETIC_ONLY", "1")
    dataset = Path(__file__).resolve().parents[2] / "evals/features/hea751-disconnect-keep-memory.yaml"
    script = yaml.safe_load(dataset.read_text())["cases"][0]["metadata"]["mac_first_calendar"]
    script["chat_titles"] = ["I rehearse with the brass band.", "I volunteer at the orchard."]
    asyncio.run(replay_first_calendar(load_settings(), tmp_path, script))
