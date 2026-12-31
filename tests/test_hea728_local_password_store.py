"""Drive the native vault against synthetic macOS service responses."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "HearthApp"


@pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc"),
    reason="The vault requires the macOS Security and LocalAuthentication SDKs.",
)
def test_local_password_store_uses_biometric_keychain_and_fails_closed(tmp_path):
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
    result = subprocess.run(
        [str(binary)], check=False, capture_output=True, text=True, timeout=15, env=env,
    )
    assert result.returncode == 0, result.stderr
    assert (result.stdout, result.stderr) == ("", "")
