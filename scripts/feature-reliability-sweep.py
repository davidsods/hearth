#!/usr/bin/env python3
"""Run every evals/features dataset five times on a local model and record the results (HEA-66).

    <eval venv>/bin/python scripts/feature-reliability-sweep.py --state /tmp/sweep.jsonl

macOS only. Each dataset runs in scripts/feature-sweep.sb: localhost network only, no app
automation, no personal data stores. One line per dataset is appended to --state, so an
interrupted sweep resumes; --out then writes the committed summary from it.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
FEATURES = ROOT / "evals/features"
DEFAULT_OUT = ROOT / "evals/baselines/nb/features-qwen4.json"
MODEL = "qwen4:35b-a3b"
REPEAT, SEED = 5, 42
# Datasets this sweep cannot score on MODEL, with the reason shown in the report.
NOT_SCORED = {"hea216-simulated-user": "needs a second local model (gpt-oss:20b) to play the user"}
_ROW = re.compile(r"^(PASS|FAIL|FLAKY|SKIP|GAP)\t([^\t]+)\t(\d+)/(\d+)\t[^\t]*\tp50=([\d.]+)s p95=([\d.]+)s(.*)$")


# The onboarding fixture has no per-repeat tally: PASS means every repeat matched. It never calls a model.
_FIXTURE_ROW = re.compile(r"^(PASS|FAIL)\t([^\t]+)$")


def _gate_helpers():
    spec = importlib.util.spec_from_file_location("feature_gate", ROOT / "scripts/ci-check-feature-ticket-case.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["feature_gate"] = module
    spec.loader.exec_module(module)
    return module


GATE = _gate_helpers()


def parse_rows(output: str) -> dict[str, dict]:
    """Per-case results from the eval runner's tab-separated lines."""
    rows = {}
    for line in output.splitlines():
        if fixture := _FIXTURE_ROW.match(line):
            passed = fixture[1] == "PASS"
            rows[fixture[2]] = {"status": fixture[1].lower(), "passed": REPEAT * passed, "runs": REPEAT,
                                "p50_s": 0.0, "p95_s": 0.0, "scripted_reply": True}
            continue
        if not (match := _ROW.match(line)):
            continue
        status, name, passed, runs, p50, p95, rest = match.groups()
        rows[name] = {"status": status.lower(), "passed": int(passed), "runs": int(runs),
                      "p50_s": float(p50), "p95_s": float(p95)}
        if status != "PASS" and (reason := [part for part in rest.split("\t") if part.strip()
                                            and not part.startswith(("[", "outcome_consistent", "traces="))]):
            rows[name]["reason"] = reason[-1].strip()[:300]
    return rows


def classify(path: Path) -> str | None:
    """Why this dataset is not scored, or None when it is."""
    if path.stem in NOT_SCORED:
        return NOT_SCORED[path.stem]
    body = path.read_text(encoding="utf-8")
    try:
        yaml.safe_load(body)
    except yaml.YAMLError as exc:
        return f"does not parse: {str(exc).splitlines()[0]}"
    if GATE.is_pydantic_eval_dataset(body):
        return None
    return "live round-trip script, not an eval dataset" if GATE.is_roundtrip_dataset(body) else "not an eval dataset"


def scripted_replies(path: Path) -> set[str]:
    """Cases written with a fixed model reply. Some steps bypass it, so the model may still answer a few."""
    cases = yaml.safe_load(path.read_text(encoding="utf-8"))["cases"]
    return {case["name"] for case in cases
            if (meta := case.get("metadata") or {}).get("nb_recorded_reply") and meta.get("mock_reply") is not None}


def run_dataset(path: Path, model: str, timeout: float) -> dict:
    if reason := classify(path):
        return {"dataset": path.stem, "not_scored": reason}
    env = GATE._pythonpath_env(os.environ.copy())
    env.pop("HEARTH_EVAL_HERMETIC_ONLY", None)  # The sandbox keeps the run offline; keep model-only cases.
    routed = "NbRuntimeRouteExpectation" in path.read_text(encoding="utf-8")
    env.update(HEARTH_OLLAMA_MODEL=model, HEARTH_OLLAMA_BASE_URL="http://127.0.0.1:11434/v1",
               HEARTH_INTENT_ROUTER="hybrid" if routed else "deterministic")
    command = ["sandbox-exec", "-D", f"HOME={Path.home()}", "-f", str(ROOT / "scripts/feature-sweep.sb"),
               sys.executable, "-m", "hearth_nb.eval", "--engine", "nb", "--dataset", str(path),
               "--repeat", str(REPEAT), "--seed", str(SEED)]
    started = time.monotonic()
    try:
        proc = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout)
        output, code = proc.stdout + "\n" + proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as exc:
        output, code = (exc.stdout or b"").decode(errors="replace"), "timeout"
    rows = parse_rows(output)
    for name in scripted_replies(path) & rows.keys():
        rows[name]["scripted_reply"] = True
    result = {"dataset": path.stem, "exit": code, "seconds": round(time.monotonic() - started, 1), "cases": rows}
    if not rows:
        result["error"] = output.strip()[-600:]
    return result


def summarize(results: list[dict], model: str) -> dict:
    cases = [(r["dataset"], name, case) for r in results for name, case in r.get("cases", {}).items()]
    ran = [(d, n, c) for d, n, c in cases if c["runs"] and c["status"] not in ("skip", "gap")]
    def tally(rows):
        return {"cases": len(rows), "all_five_passed": sum(c["passed"] == c["runs"] == REPEAT for *_, c in rows)}
    def listing(keep):
        return {f"{d}/{n}": {"passed": f"{c['passed']}/{c['runs']}", **({"reason": c["reason"]} if "reason" in c else {})}
                for d, n, c in ran if keep(c)}
    return {
        "model": model, "repeat": REPEAT, "seed": SEED, "datasets": len(results),
        "model_answers": tally([row for row in ran if not row[2].get("scripted_reply")]),
        "scripted_replies": tally([row for row in ran if row[2].get("scripted_reply")]),
        "flaky": listing(lambda c: 0 < c["passed"] < c["runs"]),
        "failing": listing(lambda c: c["passed"] == 0),
        "skipped": {f"{d}/{n}": c.get("reason", c["status"]) for d, n, c in cases if c["status"] in ("skip", "gap")},
        "not_scored": {r["dataset"]: r["not_scored"] for r in results if "not_scored" in r},
        "errors": {r["dataset"]: r["error"][-300:] for r in results if "error" in r},
        "results": {r["dataset"]: {n: f"{c['passed']}/{c['runs']}" for n, c in r["cases"].items()}
                    for r in results if r.get("cases")},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--only", action="append", default=[], help="dataset file stem; repeatable")
    parser.add_argument("--timeout", type=float, default=3600, help="seconds per dataset")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("needs macOS sandbox-exec; without it a case could reach real data or the web")
    lines = args.state.read_text().splitlines() if args.state.is_file() else []
    done = {(row := json.loads(line))["dataset"]: row for line in lines}
    stems = args.only or [path.stem for path in sorted(FEATURES.glob("*.yaml"))]
    for index, stem in enumerate(stems, 1):
        if stem in done:
            continue
        done[stem] = run_dataset(FEATURES / f"{stem}.yaml", args.model, args.timeout)
        with args.state.open("a") as state:
            state.write(json.dumps(done[stem]) + "\n")
        bad = [n for n, c in done[stem].get("cases", {}).items() if c["status"] in ("fail", "flaky")]
        print(f"{index}/{len(stems)} {stem} exit={done[stem].get('exit')} {done[stem].get('seconds', 0)}s "
              f"cases={len(done[stem].get('cases', {}))} not5={bad}", flush=True)
    summary = summarize([done[stem] for stem in stems], args.model)
    args.out.write_text(json.dumps(summary, indent=1, sort_keys=False) + "\n", encoding="utf-8")
    print({k: summary[k] for k in ("model_answers", "scripted_replies")}, "flaky", len(summary["flaky"]),
          "failing", len(summary["failing"]), "errors", len(summary["errors"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
