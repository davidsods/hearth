"""Exercise the native reply layout with synthetic histories and no installed app."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def reply_markdown_binary(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("reply-markdown-build")
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    binary = tmp_path / "reply-markdown"
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(app / "Verification/ReplyMarkdownChecks.swift"),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)
    return binary


def verify_reply_markdown(binary, tmp_path, dataset):
    case = yaml.safe_load((ROOT / "evals/features" / dataset).read_text())["cases"][0]
    metadata = case["metadata"]
    subprocess.run([str(binary), str(tmp_path)], input=json.dumps({
        "prompt": case["inputs"]["prompt"],
        "reply": metadata["mock_reply"],
        "displayedReply": metadata.get("displayed_reply"),
    }), text=True, check=True, timeout=45, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    })


requires_swift = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required",
)


@requires_swift
@pytest.mark.timeout(240)
def test_hea585_reply_markdown(tmp_path, reply_markdown_binary):
    verify_reply_markdown(reply_markdown_binary, tmp_path, "hea585-mac-reply-markdown.yaml")


@requires_swift
@pytest.mark.timeout(240)
def test_hea764_quoted_drafts_and_malformed_bold(tmp_path, reply_markdown_binary):
    verify_reply_markdown(reply_markdown_binary, tmp_path, "hea764-mac-markdown-quotes-bold.yaml")
