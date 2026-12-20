"""Exercise venv-nb upgrades without a real wheelhouse or live services."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import venv
from collections.abc import Callable
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _bundled_bootstrap_command(tmp_path: Path) -> tuple[list[str], Path]:
    bundle = tmp_path / "bundled resources"
    for arch in ("arm64", "x86_64"):
        interpreter = bundle / f"python-{arch}" / "bin" / "python3"
        interpreter.parent.mkdir(parents=True)
        interpreter.symlink_to(Path(sys.executable).resolve())
    bundle_scripts = bundle / "scripts"
    (bundle_scripts / "lib").mkdir(parents=True)
    for rel in ("hearth-nb-bootstrap-bundled.sh", "lib/hearth-nb-python.sh", "lib/hearth-nb-cutover-env.sh"):
        shutil.copyfile(_SCRIPTS / rel, bundle_scripts / rel)

    wheel = bundle / "wheels" / "hearth_nb-0.1.0-py3-none-any.whl"
    wheel.parent.mkdir()
    wheel.write_bytes(b"stub wheel")
    (bundle / "manifest.json").write_text(json.dumps({
        "hearth_nb_wheel": wheel.name,
        "hearth_nb_wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
    }), encoding="utf-8")
    (bundle / "requirements.hashes.lock").touch()
    return _install_dev_dispatch_command(), bundle


def _install_dev_dispatch_command() -> list[str]:
    # Run the actual installer dispatcher without executing install-dev.sh's main routine.
    installer = (_SCRIPTS / "install-dev.sh").read_text(encoding="utf-8")
    start = installer.index("bootstrap_nb_venv_if_selected() {")
    end = installer.index("\n}\n", start) + len("\n}\n")
    dispatch = installer[start:end] + """
nb_engine_explicitly_selected() { return 0; }
log() { :; }
die() { echo "$*" >&2; exit 1; }
bootstrap_nb_venv_if_selected
"""
    return ["/bin/bash", "-euo", "pipefail", "-c", dispatch]


@pytest.fixture(params=["bundled", "checkout", "checkout-dispatch"])
def bootstrap_upgrade(
    request: pytest.FixtureRequest, tmp_path: Path,
) -> tuple[Path, Path, Callable[[], subprocess.CompletedProcess[str]]]:
    home = tmp_path / "fake home"
    support = home / "Library" / "Application Support" / "Hearth"
    venv_dir = support / "venv-nb"
    venv.create(venv_dir, with_pip=False, symlinks=True)
    python = venv_dir / "bin" / "python"
    site_packages = Path(subprocess.check_output(
        [python, "-IB", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True,
    ).strip())

    # Pip reports success without removing files from the previous install.
    python.rename(python.with_name("python-real"))
    python.write_text(
        """#!/bin/bash
set -eu
case "$1:$2" in
    -m:pip) [[ "$3" == install && "$4" == --no-index ]] && echo pip >> "${0%/*}/pip-calls" ;;
    -m:hearth_nb) [[ "$3" == cutover && "$4" == bootstrap-guard ]] ;;
    *) exec "${0%/*}/python-real" "$@" ;;
esac
""",
        encoding="utf-8",
    )
    python.chmod(0o755)
    env = {"PATH": os.defpath, "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
    if request.param == "bundled":
        command, bundle = _bundled_bootstrap_command(tmp_path)
        env["BUNDLED_NB_ROOT"] = str(bundle)
    elif request.param == "checkout-dispatch":
        checkout = tmp_path / "fake checkout"
        checkout_scripts = checkout / "scripts"
        (checkout_scripts / "lib").mkdir(parents=True)
        shutil.copyfile(_SCRIPTS / "lib/hearth-nb-python.sh", checkout_scripts / "lib/hearth-nb-python.sh")
        (checkout_scripts / "hearth-nb-bootstrap.sh").write_text("exit 42\n", encoding="utf-8")
        env.update(BUNDLED_NB_ROOT=str(tmp_path / "missing bundle"), CLONE_DIR=str(checkout))
        command = _install_dev_dispatch_command()
    else:
        guard_python = tmp_path / "guard-python"
        guard_python.write_text(
            "#!/bin/bash\ncase \"$1:$2\" in\n"
            f"    -c:*) echo {sys.version_info.major}.{sys.version_info.minor} ;;\n"
            "    -m:hearth_nb.bootstrap_guard) exit 0 ;;\n"
            "    *) exit 1 ;;\nesac\n",
            encoding="utf-8",
        )
        guard_python.chmod(0o755)
        (support / ".python-for-venv").write_text(f"{guard_python}\n", encoding="utf-8")
        pip = venv_dir / "bin" / "pip"
        pip.write_text('#!/bin/bash\n[[ "$1" == install ]] && echo pip >> "${0%/*}/pip-calls"\n', encoding="utf-8")
        pip.chmod(0o755)
        command = ["/bin/bash", str(_SCRIPTS / "hearth-nb-bootstrap.sh"), str(_SCRIPTS.parent), str(support)]

    def bootstrap() -> subprocess.CompletedProcess[str]:
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
        if result.returncode == 0 and request.param == "checkout":
            assert "hearth-nb ready" in result.stdout
        return result

    return venv_dir, site_packages, bootstrap


def test_upgrade_removes_only_stale_action_fixture(bootstrap_upgrade, request: pytest.FixtureRequest) -> None:
    _, site_packages, bootstrap = bootstrap_upgrade
    browser = site_packages / "hearth_nb" / "browser"
    cache = browser / "__pycache__"
    stale = [browser / "action_fixture.py", browser / "action_fixture.pyc",
             cache / "action_fixture.cpython-312.pyc", cache / "action_fixture.cpython-312.opt-1.pyc"]
    unrelated = [browser / "action_fixture_extra.py", cache / "action_fixture_extra.cpython-312.pyc",
                 cache / "action_fixture.pyc",
                 site_packages / "other_package" / "action_fixture.py"]
    for path in stale + unrelated:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"original bytes")

    for _ in range(2):  # The upgrade also succeeds when the stale files are already absent.
        result = bootstrap()
        assert result.returncode == 0, result.stdout + result.stderr
        assert all(not path.exists() for path in stale)
    assert all(path.read_bytes() == b"original bytes" for path in unrelated)
    if request.node.callspec.params["bootstrap_upgrade"] != "checkout":
        # An existing venv-nb is cleaned in place, without re-running the package install.
        assert not (venv_dir_of(site_packages) / "bin" / "pip-calls").exists()


def venv_dir_of(site_packages: Path) -> Path:
    for parent in site_packages.parents:
        if parent.name == "venv-nb":
            return parent
    raise AssertionError(site_packages)


def test_upgrade_refuses_symlinked_venv_root(bootstrap_upgrade, tmp_path: Path) -> None:
    venv_dir, site_packages, bootstrap = bootstrap_upgrade
    stale = site_packages / "hearth_nb" / "browser" / "action_fixture.py"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"outside venv")
    external = tmp_path / "other venv"
    external_stale = external / stale.resolve().relative_to(venv_dir.resolve())
    venv_dir.rename(external)
    venv_dir.symlink_to(external, target_is_directory=True)

    result = bootstrap()
    assert result.returncode != 0
    assert "refusing symlinked venv-nb" in result.stderr
    assert external_stale.read_bytes() == b"outside venv"


@pytest.mark.parametrize("linked_dir", ["site-packages", "hearth_nb", "browser", "__pycache__"])
def test_upgrade_skips_symlinked_package_dir(bootstrap_upgrade, tmp_path: Path, linked_dir: str) -> None:
    _, site_packages, bootstrap = bootstrap_upgrade
    cache = site_packages / "hearth_nb" / "browser" / "__pycache__"
    cache.mkdir(parents=True)
    stale = cache / "action_fixture.cpython-312.pyc"
    stale.write_bytes(b"outside venv")
    directory = next(path for path in (cache, *cache.parents) if path.name == linked_dir)
    external = tmp_path / "other package directory"
    external_stale = external / stale.relative_to(directory)
    directory.rename(external)
    directory.symlink_to(external, target_is_directory=True)

    result = bootstrap()
    assert result.returncode == 0, result.stdout + result.stderr
    assert external_stale.read_bytes() == b"outside venv"


def test_checkout_dispatch_tolerates_older_checkout_without_cleanup_helper(tmp_path: Path) -> None:
    """An existing checkout kept by clone_repo may predate the cleanup helper; install must not fail."""
    home = tmp_path / "fake home"
    venv_dir = home / "Library" / "Application Support" / "Hearth" / "venv-nb"
    venv.create(venv_dir, with_pip=False, symlinks=True)
    stale = Path(subprocess.check_output(
        [venv_dir / "bin" / "python", "-IB", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True,
    ).strip()) / "hearth_nb" / "browser" / "action_fixture.py"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"stale")

    checkout_lib = tmp_path / "older checkout" / "scripts" / "lib"
    checkout_lib.mkdir(parents=True)
    # Fixed inline stand-in for a pre-HEA-377 library: defines no cleanup helper.
    old_lib = (
        "#!/usr/bin/env bash\n"
        "# Older checkout library without the HEA-377 stale action_fixture cleanup helper.\n"
        "hearth_nb_require_python() {\n"
        "  :\n"
        "}\n"
    )
    assert "hearth_nb_remove_stale_action_fixture" not in old_lib
    (checkout_lib / "hearth-nb-python.sh").write_text(old_lib, encoding="utf-8")

    result = subprocess.run(
        _install_dev_dispatch_command(),
        env={"PATH": os.defpath, "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1",
             "BUNDLED_NB_ROOT": str(tmp_path / "missing bundle"), "CLONE_DIR": str(checkout_lib.parents[1])},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "command not found" not in result.stderr
