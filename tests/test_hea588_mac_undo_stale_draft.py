"""Drive the focused native composer in isolated AppKit windows."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.timeout(240)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS AppKit and Swift SDK required")
def test_native_undo_draft_and_send(tmp_path):
    empty, nonempty = yaml.safe_load(
        (ROOT / "evals/features/hea588-mac-undo-stale-draft.yaml").read_text()
    )["cases"]
    app = ROOT / "HearthApp"
    project = app / "Hearth.xcodeproj/project.pbxproj"
    phase = project.read_text().split("/* Begin PBXSourcesBuildPhase section */")[1].split(
        "/* End PBXSourcesBuildPhase section */"
    )[0]
    binary = tmp_path / "composer-undo-draft"
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(app / "Verification/ComposerUndoDraftChecks.swift"),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)

    guards = tmp_path / "chat-guards"
    guard_phase = json.loads(subprocess.check_output([
        "plutil", "-extract", "objects.E10000000000000000000083", "json", "-o", "-", str(project),
    ], text=True))
    guard_env = dict(os.environ, SCRIPT_OUTPUT_FILE_0=str(guards))
    for index, path in enumerate(guard_phase["inputPaths"]):
        guard_env[f"SCRIPT_INPUT_FILE_{index}"] = path.replace("$(SRCROOT)", str(app))
    subprocess.run(
        [guard_phase["shellPath"], "-c", guard_phase["shellScript"]], env=guard_env, check=True, timeout=15,
    )
    (guards / "hearth_nb/__init__.py").touch()

    env = {
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
    }
    failures = []
    for case, journeys in [(empty, ("emptyReturn", "emptySend")), (nonempty, ("partial", "redo", "edit"))]:
        metadata = case["metadata"]
        for journey in journeys:
            result = subprocess.run(
                [str(binary), str(tmp_path), sys.executable, journey],
                input=json.dumps({
                    "prompt": case["inputs"]["prompt"], "reply": metadata["mock_reply"],
                    "prior": metadata.get("prior_draft", ""), "suffix": metadata.get("suffix", ""),
                }), text=True, capture_output=True, timeout=25, env=env,
            )
            print(result.stdout, end="")
            if result.returncode:
                failures.append(f"{journey}: {result.stderr.strip()}")
    assert not failures, "\n".join(failures)
