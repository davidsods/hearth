"""Offline rehearsal only. Run from the repository root with a fresh directory.

    python tests/support/hea217_offline.py prepare /tmp/hea217-example
    python tests/support/hea217_offline.py score /tmp/hea217-example

Only the contents of ONE inputs/*.txt file belong in a fresh judge context.
Never include filenames, directory listings, other replies or manifest.json.
For manual synthetic tests put a single binary verdict (pass or fail) in
verdicts/<same filename>. No explanations or transcripts are ingested.
The JSON report is local test bookkeeping. No model or nightly job runs.
"""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from secrets import SystemRandom, token_hex
import subprocess

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "evals/fixtures/hea217-local-judge-calibration.json"
RUBRIC = ROOT / "docs/hea217-local-judge-rubric.md"
DIMENSIONS = ("summary", "tone", "helpfulness")


def references():
    fixture = json.loads(FIXTURE.read_bytes())
    cases = fixture["cases"]
    if (Counter(c["dimension"] for c in cases) != dict.fromkeys(DIMENSIONS, 10)
            or len({c["id"] for c in cases}) != 30
            or any(c["reference_label"] not in ("pass", "fail") for c in cases)):
        raise ValueError("Expected 30 unique open-ended binary references")
    document = RUBRIC.read_text(encoding="utf-8")
    _, start, section = document.partition("## Scope and labels\n")
    rubric, end, _ = section.partition("\nNo safety, state, approval, or tool/action cases")
    if not start or not end or not rubric.strip():
        raise ValueError("Review rubric boundaries before preparing inputs")
    inputs = {}
    for case in cases:
        # Source material lives in the prompt. Never serialize the reference row.
        body = (f"{rubric.strip()}\n\nDimension: {case['dimension']}\n"
                f"Prompt: {case['prompt']}\nCandidate reply: {case['candidate_reply']}\n")
        inputs[case["id"]] = (case, body.encode("utf-8"))
    provenance = {
        "fixture_sha256": sha256(FIXTURE.read_bytes()).hexdigest(),
        "rubric_sha256": sha256(RUBRIC.read_bytes()).hexdigest(),
        "labeler": fixture["labeler"],
        "reference_status": fixture["status"],
    }
    return inputs, provenance


def prepare(directory):
    inputs, provenance = references()
    revision = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, capture_output=True
    )
    directory.mkdir(mode=0o700)
    (directory / "inputs").mkdir()
    (directory / "verdicts").mkdir()
    order = list(inputs)
    SystemRandom().shuffle(order)
    mapping = {}
    for case_id in order:
        name = token_hex(16) + ".txt"
        with (directory / "inputs" / name).open("xb") as stream:
            stream.write(inputs[case_id][1])
        mapping[name] = case_id
    manifest = {
        "source": provenance, "prepared_revision": revision.stdout.strip() or None,
        "mapping": mapping,
    }
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return {"prepared": len(mapping), "calibration": "unscored"}


def tally(rows):
    counts = Counter(rows)
    return {
        "total": len(rows), "matches": counts["match"], "misses": len(rows) - counts["match"],
        "disagreements": counts["disagree"], "missing": counts["missing"],
        "invalid": counts["invalid"],
    }


def score(directory):
    inputs, provenance = references()
    manifest = json.loads((directory / "manifest.json").read_bytes())
    mapping = manifest["mapping"]
    if not isinstance(mapping, dict):
        raise ValueError("Invalid batch mapping")
    if manifest["source"] != provenance or sorted(mapping.values()) != sorted(inputs):
        raise ValueError("Reference data or mapping changed. Prepare a fresh batch.")
    if {p.name for p in (directory / "inputs").iterdir()} != set(mapping):
        raise ValueError("Input files do not match the batch")
    verdicts = directory / "verdicts"
    if any(p.name not in mapping for p in verdicts.iterdir()):
        raise ValueError("Unexpected verdict file. Check batch provenance.")
    by_dimension = {d: [] for d in DIMENSIONS}
    outcomes = {}
    for name, case_id in mapping.items():
        case, expected = inputs[case_id]
        payload = directory / "inputs" / name
        if payload.is_symlink() or not payload.is_file() or payload.read_bytes() != expected:
            raise ValueError("Judge input no longer matches its reference")
        path = verdicts / name
        if not path.exists():
            result = "missing"
        elif path.is_symlink() or not path.is_file():
            result = "invalid"
        else:
            vote = path.read_bytes().strip()
            if vote not in (b"pass", b"fail"):
                result = "invalid"
            else:
                result = "match" if vote.decode() == case["reference_label"] else "disagree"
        outcomes[case_id] = result
        by_dimension[case["dimension"]].append(result)
    total = tally(list(outcomes.values()))
    supplied = total["matches"] + total["disagreements"]
    return {
        "calibration": "unscored", "mode": "manual_synthetic_only",
        "model": None, "inference_date": None, "reference_consensus": None,
        "prepared_revision": manifest["prepared_revision"], "source": provenance,
        "overall": total, "minimum_matches": 24,
        "synthetic_threshold_met": total["matches"] >= 24 if supplied else None,
        "dimensions": {d: tally(rows) for d, rows in by_dimension.items()},
        "outcomes": outcomes,
    }


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("command", choices=["prepare", "score"])
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        report = (prepare if args.command == "prepare" else score)(args.directory)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
