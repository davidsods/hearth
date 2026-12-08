"""Wheelhouse checks for the packaged hearth-nb bundle."""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _verifier():
    path = REPO / "scripts/verify_nb_wheelhouse.py"
    spec = importlib.util.spec_from_file_location("verify_nb_wheelhouse", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_cryptography_sdist_is_fetched_without_pip_building_it() -> None:
    text = (REPO / "scripts/package-bundled-daemon.sh").read_text(encoding="utf-8")
    body = text[text.index("stage_hearth_nb_bundle()") : text.index("fetch_standalone_python()")]
    assert "macosx_13_0_arm64" in body
    assert "macosx_13_0_x86_64" in body
    assert "macosx_12_0" not in body
    assert "--no-binary=:all:" not in body
    assert 'packagetype") == "sdist"' in body
    assert "cryptography sdist hash is not in the lock" in body
    daemon = text[text.index("for platform in macosx_12_0_arm64") :]
    assert "macosx_12_0_arm64" in daemon
    assert "macosx_12_0_x86_64" in daemon


def test_built_intel_cryptography_wheel_needs_the_locked_sdist_hash(tmp_path: Path) -> None:
    pinned = b"pinned-arm64-wheel"
    sdist_sha = "ab" * 32
    lock = tmp_path / "requirements.hashes.lock"
    lock.write_text(
        "demo==1.0 \\\n    --hash=sha256:"
        + _sha(pinned)
        + "\n"
        + "cryptography==51.0.1 \\\n    --hash=sha256:"
        + sdist_sha
        + "\n",
        encoding="utf-8",
    )
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "demo-1.0-py3-none-macosx_13_0_arm64.whl").write_bytes(pinned)
    (wheels / "cryptography-51.0.1-cp312-abi3-macosx_10_12_x86_64.whl").write_bytes(
        b"built-from-locked-sdist"
    )
    _verifier().verify(
        lock,
        wheels,
        require_macos_archs=True,
        cryptography_sdist_sha256=sdist_sha,
    )
    with pytest.raises(SystemExit, match="wheel hash not in lock"):
        _verifier().verify(lock, wheels, require_macos_archs=True)


def test_published_arm64_cryptography_wheel_must_match_the_lock(tmp_path: Path) -> None:
    pinned = b"pinned-x86-wheel"
    lock = tmp_path / "requirements.hashes.lock"
    lock.write_text(
        "demo==1.0 \\\n    --hash=sha256:" + _sha(pinned) + "\n",
        encoding="utf-8",
    )
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "demo-1.0-py3-none-macosx_13_0_x86_64.whl").write_bytes(pinned)
    (wheels / "cryptography-51.0.1-cp311-abi3-macosx_11_0_arm64.whl").write_bytes(
        b"not-the-published-wheel"
    )
    with pytest.raises(SystemExit, match="wheel hash not in lock"):
        _verifier().verify(
            lock,
            wheels,
            require_macos_archs=True,
            cryptography_sdist_sha256="cd" * 32,
        )
