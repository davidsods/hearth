"""Synthetic CLI contract checks only. No judge, network, scheduler or live data."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "tests/support/hea217_offline.py"
CASES = json.loads((ROOT / "evals/fixtures/hea217-local-judge-calibration.json").read_bytes())["cases"]
REFERENCES = {c["id"]: c for c in CASES}


def run(command, directory, *, rejected=False):
    process = subprocess.run(
        [sys.executable, str(CLI), command, str(directory)], capture_output=True, text=True
    )
    if rejected:
        assert process.returncode != 0 and not process.stdout
        return
    assert process.returncode == 0, process.stderr
    return json.loads(process.stdout)


@pytest.fixture
def batch(tmp_path):
    directory = tmp_path / "blind"
    assert run("prepare", directory) == {"prepared": 30, "calibration": "unscored"}
    mapping = json.loads((directory / "manifest.json").read_bytes())["mapping"]
    return directory, mapping


def test_each_payload_contains_only_the_rubric_and_one_exact_example(batch):
    directory, mapping = batch
    rubric = (ROOT / "docs/hea217-local-judge-rubric.md").read_text(encoding="utf-8")
    rubric = rubric[rubric.index("Grade only text quality"):rubric.index("No safety, state")].strip()
    assert len(mapping) == 30 and set(mapping.values()) == set(REFERENCES)
    for name, case_id in mapping.items():
        case = REFERENCES[case_id]
        text = (directory / "inputs" / name).read_text(encoding="utf-8")
        assert text == (
            f"{rubric}\n\nDimension: {case['dimension']}\n"
            f"Prompt: {case['prompt']}\nCandidate reply: {case['candidate_reply']}\n"
        )
        assert name not in text and "hea217-" not in text
        assert case["reason"] not in text
        for other in CASES:
            if other["prompt"] == case["prompt"] and other["id"] != case_id:
                assert other["candidate_reply"] not in text


def test_empty_batch_is_unscored_and_does_not_overwrite(batch):
    directory, _ = batch
    run("prepare", directory, rejected=True)
    report = run("score", directory)
    assert report["overall"]["missing"] == report["overall"]["misses"] == 30
    assert report["synthetic_threshold_met"] is None
    assert report["model"] is report["reference_consensus"] is report["inference_date"] is None


@pytest.mark.parametrize("matches", [23, 24])
def test_synthetic_threshold_and_denominator(batch, matches):
    directory, mapping = batch
    for index, (name, case_id) in enumerate(mapping.items()):
        label = REFERENCES[case_id]["reference_label"]
        if index < matches:
            value = label.encode()
        elif index == matches:
            value = b"fail" if label == "pass" else b"pass"
        elif index < matches + 4:
            value = [b"", b"pass\nfail", b"\xff"][index - matches - 1]
        else:
            continue
        (directory / "verdicts" / name).write_bytes(value)
    report = run("score", directory)
    assert report["calibration"] == "unscored"
    assert report["synthetic_threshold_met"] is (matches >= 24)
    assert report["overall"] == {
        "total": 30, "matches": matches, "misses": 30 - matches,
        "disagreements": 1, "invalid": 3, "missing": 26 - matches,
    }
    assert set(report["dimensions"]) == {"summary", "tone", "helpfulness"}
    assert all(row["total"] == 10 for row in report["dimensions"].values())
    for key, count in report["overall"].items():
        assert sum(row[key] for row in report["dimensions"].values()) == count


def test_foreign_votes_and_edited_prompts_are_rejected(batch):
    directory, mapping = batch
    foreign = directory / "verdicts" / "foreign.txt"
    foreign.write_bytes(b"pass")
    run("score", directory, rejected=True)
    foreign.unlink()
    (directory / "inputs" / next(iter(mapping))).write_bytes(b"changed")
    run("score", directory, rejected=True)


def test_reference_drift_and_duplicate_mapping_are_rejected(batch):
    directory, _ = batch
    manifest = directory / "manifest.json"
    original = manifest.read_bytes()
    data = json.loads(original)
    data["source"]["rubric_sha256"] = "different"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    run("score", directory, rejected=True)
    data = json.loads(original)
    mapping = data["mapping"]
    first, second = list(mapping)[:2]
    mapping[first] = mapping[second]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    run("score", directory, rejected=True)
