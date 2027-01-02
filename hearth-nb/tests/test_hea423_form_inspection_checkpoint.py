"""The chat handoff keeps only enough state to reread an anonymous form."""

import asyncio
from pathlib import Path

import yaml

from hearth_nb_dev.eval.browser_takeover_fixture import run_browser_takeover_fixture

_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea423-browser-resume-task.yaml"
_CASE, = yaml.safe_load(_DATASET.read_text())["cases"]


def test_form_inspection_checkpoint(tmp_path, monkeypatch):
    metadata = _CASE["metadata"]
    for key, value in metadata.items():
        if key.startswith("HEARTH_NB_"):
            monkeypatch.setenv(key, str(value))
    for scenario in (
        "match", "changed", "unavailable", "expired", "forget", "unsafe", "disabled", "approval", "missing_scope",
    ):
        with monkeypatch.context() as env:
            data_dir = tmp_path / scenario
            env.setenv("HEARTH_DATA_DIR", str(data_dir))
            if scenario == "disabled":
                env.delenv(metadata["flag"], raising=False)
            else:
                env.setenv(metadata["flag"], "1")
            fixture = dict(metadata["browser_takeover_eval_fixture"], checkpoint_scenario=scenario)
            reply = asyncio.run(run_browser_takeover_fixture(data_dir, _CASE["inputs"]["prompt"], fixture))
            if scenario == "match":
                checks = _CASE["evaluators"][0]["HearthBehaviorCheck"]
                assert all(text in reply for text in checks["require_substrings"])
                assert all(text not in reply for text in checks["forbid_substrings"])
