"""Run the synthetic first-launch flow against the app's Swift state and fixture."""

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


# A cold Swift SDK module cache can take longer than the suite default.
@pytest.mark.timeout(230)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
def test_first_launch_with_synthetic_runtime_and_permissions(tmp_path):
    app = ROOT / "HearthApp/Hearth"
    case = yaml.safe_load((ROOT / "evals/features/hea507-mac-first-launch-connections.yaml").read_text())["cases"][0]
    metadata = case["metadata"]
    recovery = yaml.safe_load((ROOT / "evals/features/hea552-ollama-cloud-recovery.yaml").read_text())
    contact_case = yaml.safe_load((ROOT / "evals/features/hea671-mac-chat-contact-details.yaml").read_text())["cases"][0]
    fixture = {
        "contact_case": contact_case["metadata"],
        "readinessCases": [case["metadata"]["readiness_steps"] for case in recovery["cases"]],
        "prompt": case["inputs"]["prompt"],
        "failure": metadata["runtime_failure"],
        "progress": metadata["runtime_progress"],
        "outcomes": metadata["permission_outcomes"],
    }
    binary = tmp_path / "first-launch-checks"
    project = ROOT / "HearthApp/Hearth.xcodeproj/project.pbxproj"
    build_sources = set(project.read_text().split("/* Begin PBXSourcesBuildPhase section */")[1]
                        .split("/* End PBXSourcesBuildPhase section */")[0].split())
    subprocess.run(
        [
            "swiftc",
            "-swift-version", "5",
            "-whole-module-optimization",
            "-module-cache-path", str(tmp_path / "modules"),
            "-o", str(binary),
            str(ROOT / "HearthApp/Verification/FirstLaunchChecks.swift"),
            str(ROOT / "HearthApp/MapDirections/MapDirectionsContract.swift"),
            *(str(path) for path in sorted(app.glob("*.swift"))
              if path.name in build_sources and path.name != "HearthApp.swift"),
        ],
        check=True,
        timeout=180,
    )
    guards = tmp_path / "chat-guards"
    phase = json.loads(subprocess.check_output(
        ["plutil", "-extract", "objects.E10000000000000000000083", "json", "-o", "-", str(project)],
        text=True,
    ))
    build_env = dict(os.environ, SCRIPT_OUTPUT_FILE_0=str(guards))
    for index, path in enumerate(phase["inputPaths"]):
        build_env[f"SCRIPT_INPUT_FILE_{index}"] = path.replace("$(SRCROOT)", str(project.parent.parent))
    subprocess.run([phase["shellPath"], "-c", phase["shellScript"]], env=build_env, check=True, timeout=15)
    # Each guard runs in a fresh Python process. Register in the bundled copy it imports.
    redaction = guards / "hearth_nb/secret_redaction.py"
    with redaction.open("a", encoding="utf-8") as module:
        module.write(f"\nregister_exact_secret({contact_case['metadata']['exact_secret']!r})\n")
    python = next(
        (
            candidate
            for candidate in (
                sys.executable if sys.version_info >= (3, 11) else None,
                "/Applications/Hearth.app/Contents/Resources/hearth-nb/python-arm64/bin/python3",
                shutil.which("python3.13"),
                shutil.which("python3.12"),
                "/opt/homebrew/bin/python3.13",
                "/opt/homebrew/bin/python3.12",
            )
            if candidate and Path(candidate).exists()
        ),
        None,
    )
    assert python, "Python 3.11+ is required for the draft-storage policy"
    # The copied guards are namespace packages. An installed hearth_nb can
    # otherwise shadow them even with Python's isolated mode enabled.
    guard_python = tmp_path / "guard-python"
    guard_python.write_text(f'#!/bin/sh\nexec {shlex.quote(python)} -S "$@"\n')
    guard_python.chmod(0o700)
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        CFFIXED_USER_HOME=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path),
        OLLAMA_MODELS=str(tmp_path / "models"),
        HEARTH_OLLAMA_MODEL="synthetic:model",
        HEARTH_NB_CONTACT_MESSAGE_DRAFT_ENABLED="1",
        HEARTH_NB_SEND_ENABLED="0",
    )
    subprocess.run(
        [str(binary), str(guards), str(guard_python), str(tmp_path / "history")],
        input=json.dumps(fixture), text=True, check=True, timeout=30, env=env,
    )
