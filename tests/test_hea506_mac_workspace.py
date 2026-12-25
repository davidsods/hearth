"""Exercise HEA-506 with isolated storage, a synthetic reply, and no daemon."""

import json
import os
import plistlib
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "HearthApp"
PROJECT = APP / "Hearth.xcodeproj"
DATASET = ROOT / "evals/features/hea506-salt-cobalt-mac-workspace.yaml"
requires_swift = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required",
)


@pytest.fixture(scope="module")
def workspace_host(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("workspace-host")
    app = tmp_path / "HearthWorkspaceFixture.app"
    binary = app / "Contents/MacOS/HearthWorkspaceFixture"
    binary.parent.mkdir(parents=True)
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": f"com.hearth.workspace.fixture.{uuid.uuid4().hex}",
        "CFBundleExecutable": binary.name,
        "CFBundleName": "Hearth Workspace Fixture",
        "CFBundlePackageType": "APPL",
    }))
    project_file = PROJECT / "project.pbxproj"
    source_phases = project_file.read_text().split("/* Begin PBXSourcesBuildPhase section */")[1]
    source_names = set(source_phases.split("/* End PBXSourcesBuildPhase section */")[0].split())
    subprocess.run([
        "swiftc", "-swift-version", "5", "-D", "DEBUG", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(APP / "Verification/WorkspaceChecks.swift"),
        *(str(path) for path in sorted((APP / "Hearth").glob("*.swift"))
          if path.name in source_names and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)
    guards = tmp_path / "chat-guards"
    guard_phase = json.loads(subprocess.check_output(
        ["plutil", "-extract", "objects.E10000000000000000000083", "json", "-o", "-", str(project_file)],
        text=True,
    ))
    env = dict(os.environ, SCRIPT_OUTPUT_FILE_0=str(guards))
    for index, path in enumerate(guard_phase["inputPaths"]):
        env[f"SCRIPT_INPUT_FILE_{index}"] = path.replace("$(SRCROOT)", str(APP))
    subprocess.run([guard_phase["shellPath"], "-c", guard_phase["shellScript"]], env=env, check=True, timeout=15)
    # Keep the staged guards ahead of any hearth_nb package installed in the test venv.
    (guards / "hearth_nb/__init__.py").touch()
    return app, binary, guards


@pytest.fixture
def workspace_fixture(tmp_path):
    metadata = yaml.safe_load(DATASET.read_text())["cases"][0]["metadata"]
    data = {
        "messages": metadata["workspace_messages"],
        "history": metadata["workspace_v3_history"],
        "replyPrefix": metadata["workspace_reply_prefix"],
    }
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps(data))
    history = tmp_path / "history"
    history.mkdir()
    (history / "local-chat-v3.json").write_text(json.dumps(data["history"]))
    return fixture, history


@requires_swift
@pytest.mark.timeout(240)
@pytest.mark.parametrize("has_legacy", [True, False], ids=["upgrade", "fresh"])
def test_workspace_reopens_separate_v3_chats_and_matches_palette(workspace_host, workspace_fixture, has_legacy):
    _, binary, guards = workspace_host
    fixture, history = workspace_fixture
    legacy = history / "local-chat-v3.json"
    preview = history / "local-chat-v2.json"
    before = legacy.read_bytes() if has_legacy else None
    if has_legacy:
        preview.write_text(json.dumps([{"role": "user", "content": "Bearer synthetic-preview-credential"}]))
    else:
        legacy.unlink()
        fixture.write_text(json.dumps(dict(json.loads(fixture.read_text()), history=[])))
    for operation in ("seed", "reopen"):
        subprocess.run(
            [str(binary), operation, str(fixture), str(history), str(guards), sys.executable],
            check=True, timeout=25,
        )
        assert not preview.exists()
    assert (legacy.read_bytes() if legacy.exists() else None) == before


@requires_swift
def test_workspace_preserves_unreadable_v3_after_preview_cleanup(workspace_host, workspace_fixture):
    _, binary, guards = workspace_host
    fixture, history = workspace_fixture
    preview = history / "local-chat-v2.json"
    preview.write_text("synthetic preview")
    legacy = history / "local-chat-v3.json"
    legacy.write_bytes(b"invalid v3 JSON")
    subprocess.run(
        [str(binary), "unreadable", str(fixture), str(history), str(guards), sys.executable],
        check=True, timeout=25,
    )
    assert not preview.exists()
    assert legacy.read_bytes() == b"invalid v3 JSON"


@requires_swift
@pytest.mark.parametrize("workspace_flag", ["on", "off"])
def test_first_launch_completion_hands_off_to_workspace(workspace_host, workspace_flag):
    _, binary, _ = workspace_host
    subprocess.run([str(binary), "first-launch", workspace_flag], check=True, timeout=25)


@requires_swift
@pytest.mark.timeout(510)
@pytest.mark.skipif(os.environ.get("HEA506_RUN_UI_TESTS") != "1", reason="requires GUI Xcode runner")
def test_workspace_ui_relaunch(workspace_host, workspace_fixture, tmp_path):
    app, _, guards = workspace_host
    fixture, history = workspace_fixture
    subprocess.run(["codesign", "--sign", "-", str(app)], check=True, timeout=30)
    env = dict(os.environ, TEST_RUNNER_HEA506_CONFIGURATION=json.dumps({
        "app": str(app),
        "arguments": ["ui", str(fixture), str(history), str(guards), sys.executable],
        "fixture": str(fixture),
    }))
    subprocess.run([
        "xcodebuild", "test", "-project", str(PROJECT), "-scheme", "HearthWorkspaceUI",
        "-destination", "platform=macOS", "-derivedDataPath", str(tmp_path / "build"),
        "-only-testing:HearthWorkspaceUITests", "-parallel-testing-enabled", "NO",
    ], env=env, check=True, timeout=300)
