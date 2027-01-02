"""Exercise native pending messages, Stop, and streaming with synthetic histories and no installed app."""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
pytestmark = [
    pytest.mark.timeout(60, func_only=True),
    pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required"),
]


@pytest.fixture(scope="module")
def stop_reply_checks(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("stop-reply-checks")
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    binary = tmp_path / "composer-checks"
    # Reuse SDK modules across native harnesses, outside the per-run basetemp.
    default_cache = Path(tempfile.gettempdir()) / f"hearth-clock-swift-modules-{os.getuid()}"
    modules = Path(os.environ.get("SWIFT_MODULE_CACHE_PATH") or default_cache)
    modules.mkdir(mode=0o700, exist_ok=True)
    command = [
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(modules), "-o", str(binary),
        str(app / "Verification/StopReplyChecks.swift"),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ]
    # The driver can leave frontend jobs writing into basetemp if only it is killed.
    with subprocess.Popen(command, start_new_session=True) as compiler:
        try:
            # On a cold Command Line Tools install, Swift rebuilds SDK modules from interfaces.
            returncode = compiler.wait(timeout=1200)
        except subprocess.TimeoutExpired:
            os.killpg(compiler.pid, signal.SIGKILL)
            raise
    if returncode:
        raise subprocess.CalledProcessError(returncode, command)
    guards = tmp_path / "chat-guards"
    guard_phase = json.loads(subprocess.check_output([
        "plutil", "-extract", "objects.E10000000000000000000083", "json", "-o", "-",
        str(app / "Hearth.xcodeproj/project.pbxproj"),
    ], text=True))
    env = dict(os.environ, SCRIPT_OUTPUT_FILE_0=str(guards))
    for index, path in enumerate(guard_phase["inputPaths"]):
        env[f"SCRIPT_INPUT_FILE_{index}"] = path.replace("$(SRCROOT)", str(app))
    subprocess.run([guard_phase["shellPath"], "-c", guard_phase["shellScript"]], env=env, check=True, timeout=15)
    (guards / "hearth_nb/__init__.py").touch()
    return binary, guards


def run_workspace_check(stop_reply_checks, tmp_path, fixture, *args):
    binary, guards = stop_reply_checks
    subprocess.run([
        str(binary), str(tmp_path), sys.executable, str(guards), *args,
    ], input=json.dumps(fixture), text=True, check=True, timeout=25, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    })


def test_hea559_stop_reply(stop_reply_checks, tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea788-mac-pending-message-stop-default-on.yaml").read_text())["cases"][0]
    run_workspace_check(stop_reply_checks, tmp_path, {
        "prompt": case["inputs"]["prompt"], "other": case["metadata"]["other"],
        "reply": case["metadata"]["mock_reply"],
    })


def test_hea778_mac_streaming_reply(stop_reply_checks, tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea778-mac-streaming-reply.yaml").read_text())["cases"][0]
    metadata = case["metadata"]
    assert "".join(metadata["chunks"]) == metadata["mock_reply"]
    run_workspace_check(stop_reply_checks, tmp_path, {
        "prompt": case["inputs"]["prompt"], **metadata,
    }, "streaming")
