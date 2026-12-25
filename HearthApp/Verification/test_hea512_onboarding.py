"""Run the HEA-512 fixture against Hearth.app's Swift onboarding code."""

import json
import shutil
import sys
from pathlib import Path

import pytest
from hearth_nb_dev.eval import onboarding_fixture

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "evals/features" / onboarding_fixture.DATASET_NAME
CASES = json.loads(DATASET.read_text())["cases"]
assert CASES, "The onboarding dataset must contain cases"
pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required",
)


@pytest.fixture(scope="module")
def onboarding_host(tmp_path_factory):
    return onboarding_fixture.build_host(tmp_path_factory.mktemp("onboarding-host"))


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_onboarding_fixture(case, onboarding_host, tmp_path):
    actual = onboarding_fixture.run_case(onboarding_host, tmp_path, case["metadata"]["onboarding_fixture"])
    assert actual == case["expected_output"]


@pytest.mark.parametrize("installed", [True, False], ids=["restart", "bootstrap"])
def test_invalid_model_has_no_setup_side_effects(onboarding_host, tmp_path, installed):
    saved = "llama3.2" if installed else None
    fixture = {
        "qwenEnabled": True, "ramGib": 64, "ollamaFreeGib": 100, "installed": installed,
        "savedModel": saved, "editedModel": "invalid;model", "availableModels": ["invalid;model"],
        "attempts": [{"running": installed, "configurationReady": installed}],
    }
    (result,) = onboarding_fixture.run_case(onboarding_host, tmp_path, fixture)
    assert result["failure"] == "invalid_model"
    assert result["restart"] == "none"
    assert result["events"] == []
    assert result.get("persistedModel") == saved
    assert result["envChange"] == "unchanged"


def test_unsupported_host_with_a_different_selection(onboarding_host, tmp_path):
    fixture = {
        "qwenEnabled": True, "ramGib": 64, "ollamaFreeGib": 100, "installed": True,
        "savedModel": "llama3.2", "suggestedModel": "llama3.2", "editedModel": "qwen4:35b-a3b",
        "availableModels": ["qwen4:35b-a3b"], "supportsHearth": False,
        "attempts": [{"running": True, "configurationReady": True}],
    }
    (result,) = onboarding_fixture.run_case(onboarding_host, tmp_path, fixture)
    assert result["blocksHost"] is True


def test_nb_runner_rejects_mismatched_swift_output(onboarding_host, tmp_path, monkeypatch, capsys):
    dataset = tmp_path / DATASET.name
    dataset.write_text(json.dumps({"cases": [{**CASES[0], "expected_output": []}]}))
    monkeypatch.setattr(onboarding_fixture, "build_host", lambda _build: onboarding_host)
    assert onboarding_fixture.run(["--dataset", str(dataset), "--engine", "nb"]) == 1
    assert f"FAIL\t{CASES[0]['name']}" in capsys.readouterr().out


def test_installer_rollback_survives_model_replacement_boundary(onboarding_host, tmp_path):
    import subprocess
    from hearth_nb_dev.eval import onboarding_fixture

    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    sources = project.split("/* Begin PBXSourcesBuildPhase section */")[1]
    source_names = set(sources.split("/* End PBXSourcesBuildPhase section */")[0].split())
    binary = tmp_path / "env-lock-race"
    subprocess.run(
        [
            "swiftc", "-swift-version", "5", "-module-cache-path", str(tmp_path / "modules"),
            "-o", str(binary), str(app / "Verification/EnvLockRaceChecks.swift"),
            str(app / "MapDirections/MapDirectionsContract.swift"),
            *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
              if path.name in source_names and path.name != "HearthApp.swift"),
        ],
        check=True, timeout=180,
    )
    scratch = tmp_path / "race"
    scratch.mkdir()
    result = json.loads(subprocess.check_output([str(binary), str(scratch)], text=True, timeout=20))
    assert result["installerBlockedAtBoundary"] is True
    assert result["rollbackPreserved"] is True
