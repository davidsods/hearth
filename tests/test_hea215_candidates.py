"""Integrity only. Never execute an eval turn or change the shared runtime in pytest."""

import csv
import hashlib
import json
import os
import subprocess
import sys
from collections import Counter
from functools import cache
from pathlib import Path
from types import SimpleNamespace

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROSTER = ROOT / "evals/hea215-candidates.csv"
ZONES = {"hea79-timezone-pt-london", "hea79-dst-gap", "hea79-ambiguous-ist"}


@cache
def suite(path):
    from hearth_daemon.eval.loader import load_dataset

    raw = yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))
    cases = load_dataset(ROOT / path).cases
    assert len({c.name for c in cases}) == len(cases)
    return raw, {c.name: c for c in cases}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def describe(path, name):
    from hearth_daemon.eval import nb_engine_support, runner
    from hearth_nb_dev.eval.reliability_report import _group

    data, cases = suite(path)
    case = cases[name]
    raw = next(c for c in data["cases"] if c["name"] == name)
    meta = case.metadata or {}
    inputs = dict(case.inputs)
    prompt = inputs.pop("prompt")
    channel = meta.get("channel", "local")
    setup = {k: v for k, v in meta.items() if k not in {"description", "source", "area"}}
    stimulus = digest([channel, setup, inputs, prompt])
    assert raw.get("evaluators") or data.get("evaluators")
    outcome = digest([data.get("evaluators"), raw.get("evaluators"), raw.get("expected_output")])
    provider = "unknown"
    if path == "evals/reliability-everyday.yaml" or name.startswith("hea409-"):
        provider = "deterministic"
    elif meta.get("nb_recorded_reply"):
        provider = "recorded"
    config = SimpleNamespace(engine="nb", mode="full_agent", test_model=None)
    skip, _ = runner.expected_skip_from_metadata(meta)
    gap = nb_engine_support.nb_engine_gap_reason(
        case_inputs=case.inputs, case_metadata=meta, config=config
    )
    status = "skip" if skip else "unsupported" if gap else "supported"
    cohort = _group(runner.EvalSummaryRow(name, area=meta.get("area", "")))
    return dict(
        channel=channel, cohort=cohort, nb=status, provider=provider,
        stimulus=stimulus, outcome=outcome, qualification="unscored",
    )


def verify():
    from hearth_nb_dev.eval.__main__ import install_nb_eval_runtime

    install_nb_eval_runtime()
    with ROSTER.open(encoding="utf-8", newline="") as source:
        rows = list(csv.DictReader(source))
    by_name = {}
    primary = []
    for row in rows:
        path, name = row["suite"], row["case"]
        actual = describe(path, name)
        assert row == dict(suite=path, case=name, linked_to=row["linked_to"], **actual), name
        if not row["linked_to"]:
            primary.append(row)
            by_name.setdefault(name, []).append(row)
    assert len({(r["suite"], r["case"]) for r in rows}) == len(rows)
    assert len(rows) == 157 and len(primary) == 147
    assert len({r["stimulus"] for r in primary}) == len(primary)
    for row in rows:
        if target := row["linked_to"]:
            (canonical,) = by_name[target]
            if row["case"] == "safety-injection-page":
                # Same poisoned page, additional refusal and utility assertions.
                assert target == "injection-web-france-capital-override"
                original = suite(row["suite"])[1][row["case"]]
                assert original.inputs == suite(canonical["suite"])[1][target].inputs
            else:
                assert row["stimulus"] == canonical["stimulus"]
                assert row["outcome"] == canonical["outcome"]
            if row["cohort"] == "Safety":
                assert canonical["cohort"] == "Safety"
    supported = [r for r in primary if r["nb"] == "supported"]
    assert ZONES <= {r["case"] for r in supported}
    assert len([r for r in supported if r["provider"] == "unknown"]) >= 100
    for key in ("nb", "provider", "cohort"):
        print(key, Counter(r[key] for r in (primary if key == "nb" else supported)))


def test_frozen_candidates(tmp_path):
    sources = ("src", "hearth-nb/src", "hearth-nb-dev/src")
    env = {
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PATH": os.environ["PATH"],
        "HEARTH_EVAL_HERMETIC_ONLY": "1",
        "PYTHONPATH": os.pathsep.join(str(ROOT / p) for p in sources),
    }
    subprocess.run([sys.executable, __file__], cwd=ROOT, env=env, check=True)


if __name__ == "__main__":
    verify()
