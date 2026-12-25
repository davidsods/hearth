"""Run the macOS onboarding fixture against the ticket's expected output."""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

DATASET_NAME = "hea512-qwen4-onboarding-wizard-restart.yaml"
ROOT = Path(__file__).resolve().parents[4]


def build_host(build: Path) -> Path:
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    sources = project.split("/* Begin PBXSourcesBuildPhase section */")[1]
    source_names = set(sources.split("/* End PBXSourcesBuildPhase section */")[0].split())
    binary = build / "onboarding-checks"
    subprocess.run(
        [
            "swiftc", "-swift-version", "5", "-whole-module-optimization",
            "-module-cache-path", str(build / "modules"), "-o", str(binary),
            str(app / "Verification/OnboardingChecks.swift"),
            str(app / "MapDirections/MapDirectionsContract.swift"),
            *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
              if path.name in source_names and path.name != "HearthApp.swift"),
        ],
        check=True,
        timeout=180,
    )
    return binary


def run_case(binary: Path, scratch: Path, fixture: dict) -> list:
    actual = subprocess.check_output(
        [str(binary), str(scratch)], input=json.dumps(fixture), text=True, timeout=15,
    )
    return json.loads(actual)


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True, type=Path)
    parser.add_argument("--engine", choices=["nb"], default="nb")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--seed", type=int, default=42, help="Recorded for this deterministic fixture")
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--check-schema", action="store_true")
    args = parser.parse_args(argv)
    cases = json.loads(args.dataset.read_text())["cases"]
    names = {case["name"] for case in cases}
    if not cases or len(names) != len(cases) or set(args.case) - names or args.repeat < 1:
        parser.error("Require unique, known cases and a positive repeat count")
    cases = [case for case in cases if not args.case or case["name"] in args.case]
    for case in cases:
        if not isinstance(case["metadata"]["onboarding_fixture"], dict) or not isinstance(case["expected_output"], list):
            parser.error(f"Invalid onboarding fixture case {case['name']}")
    if args.check_schema:
        print(f"Loaded {len(cases)} onboarding fixture cases")
        return 0
    if sys.platform != "darwin":
        parser.error("The onboarding fixture requires the macOS Swift SDK")

    passed = 0
    with tempfile.TemporaryDirectory(prefix="hearth-onboarding-") as build:
        binary = build_host(Path(build))
        for case in cases:
            for _ in range(args.repeat):
                with tempfile.TemporaryDirectory(dir=build) as scratch:
                    actual = run_case(binary, Path(scratch), case["metadata"]["onboarding_fixture"])
                if actual != case["expected_output"]:
                    print(f"FAIL\t{case['name']}\nExpected {case['expected_output']!r}\nActual {actual!r}")
                    break
            else:
                passed += 1
                print(f"PASS\t{case['name']}")
    print(f"nb-hermetic: {passed}/{len(cases)} passed (repeat={args.repeat}, seed={args.seed})")
    return int(passed != len(cases))
