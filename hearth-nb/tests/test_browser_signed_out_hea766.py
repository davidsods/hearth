"""The signed-out chat flow through the Playwright boundary."""

import asyncio
from pathlib import Path

import pytest
import yaml
from hearth_nb_dev.eval.browser_takeover_fixture import run_browser_takeover_fixture

_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea766-browser-signed-out-prompt.yaml"
_CASES = yaml.safe_load(_DATASET.read_text())["cases"]


@pytest.mark.parametrize("case", _CASES, ids=[case["name"] for case in _CASES])
def test_signed_out_takeover_requires_owner_acceptance_and_rereads_task(case, tmp_path, monkeypatch):
    metadata = case["metadata"]
    monkeypatch.setenv(metadata["flag"], "1")
    for key, value in metadata.items():
        if key.startswith("HEARTH_NB_"):
            monkeypatch.setenv(key, str(value))
    reply = asyncio.run(run_browser_takeover_fixture(
        tmp_path, case["inputs"]["prompt"], metadata["browser_takeover_eval_fixture"],
    ))
    check = case["evaluators"][0]["HearthBehaviorCheck"]
    for text in check["require_substrings"]:
        assert text in reply
    for text in check.get("forbid_substrings", []):
        assert text not in reply
