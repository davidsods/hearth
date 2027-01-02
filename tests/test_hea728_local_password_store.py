"""Drive the native vault against synthetic macOS service responses."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "HearthApp"

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc"),
    reason="The vault requires the macOS Security and LocalAuthentication SDKs.",
)


@pytest.fixture(scope="module")
def run_vault_checks(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("native-vault")
    binary = tmp_path / "keychain-vault-checks"
    home = tmp_path / "home"
    home.mkdir()
    env = dict(os.environ, HOME=str(home), CFFIXED_USER_HOME=str(home), XDG_CONFIG_HOME=str(home))
    subprocess.run(
        [
            "swiftc", "-swift-version", "5",
            "-module-cache-path", str(tmp_path / "modules"),
            "-o", str(binary),
            str(APP / "Hearth/KeychainVault.swift"),
            str(APP / "Verification/KeychainVaultChecks.swift"),
        ],
        check=True, timeout=90, env=env,
    )
    def run(*args):
        result = subprocess.run(
            [str(binary), *args], check=False, capture_output=True, text=True, timeout=15, env=env,
        )
        assert result.returncode == 0, result.stderr
        assert (result.stdout, result.stderr) == ("", "")

    return run


def test_local_password_store_uses_biometric_keychain_and_fails_closed(run_vault_checks):
    run_vault_checks()


def test_keychain_reset_purges_only_owned_items_and_can_retry(run_vault_checks, tmp_path):
    dataset = ROOT / "evals/features/hea849-mac-app-keychain-purge.yaml"
    metadata = yaml.safe_load(dataset.read_text())["cases"][0]["metadata"]
    fixture = tmp_path / "keychain-reset.json"
    fixture.write_text(json.dumps(metadata["keychain"]))
    run_vault_checks(str(fixture))
