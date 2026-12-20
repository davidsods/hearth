"""Exercise the bundled installer upgrade without a wheelhouse or live services."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def test_bundled_upgrade_removes_only_stale_action_fixture(tmp_path: Path) -> None:
    home = tmp_path / "fake home"
    support = home / "Library" / "Application Support" / "Hearth"
    venv_dir = support / "venv-nb"
    venv.create(venv_dir, with_pip=False, symlinks=True)
    python = venv_dir / "bin" / "python"
    site_packages = Path(subprocess.check_output(
        [python, "-IB", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True,
    ).strip())

    # Pip reports success without replacing the installed package, as it can for 0.1.0.
    python.rename(python.with_name("python-real"))
    python.write_text(
        """#!/bin/bash
set -eu
case "$1:$2" in
    -m:pip) [[ "$3" == install && "$4" == --no-index ]] ;;
    -m:hearth_nb) [[ "$3" == cutover && "$4" == bootstrap-guard ]] ;;
    *) exec "${0%/*}/python-real" "$@" ;;
esac
""",
        encoding="utf-8",
    )
    python.chmod(0o755)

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

    browser = site_packages / "hearth_nb" / "browser"
    cache = browser / "__pycache__"
    stale = [browser / "action_fixture.py", cache / "action_fixture.cpython-312.pyc",
             cache / "action_fixture.cpython-312.opt-1.pyc"]
    unrelated = [browser / "action_fixture_extra.py", cache / "action_fixture_extra.cpython-312.pyc",
                 site_packages / "other_package" / "action_fixture.py"]
    for path in stale + unrelated:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"original bytes")

    # Run the actual installer dispatcher without executing install-dev.sh's main routine.
    installer = (_SCRIPTS / "install-dev.sh").read_text(encoding="utf-8")
    start = installer.index("bootstrap_nb_venv_if_selected() {")
    end = installer.index("\n}\n", start) + len("\n}\n")
    dispatch = installer[start:end] + """
nb_engine_explicitly_selected() { return 0; }
install_hearth_nb_dev_editable() { return 0; }
log() { :; }
bootstrap_nb_venv_if_selected
"""

    def bootstrap() -> None:
        result = subprocess.run(
            ["/bin/bash", "-euo", "pipefail", "-c", dispatch],
            env={"PATH": os.defpath, "HOME": str(home), "BUNDLED_NB_ROOT": str(bundle),
                 "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "(bundled bootstrap)" in result.stdout

    bootstrap()
    assert all(not path.exists() for path in stale)
    bootstrap()  # The same bootstrap also succeeds with the stale files already absent.
    assert all(not path.exists() for path in stale)
    assert all(path.read_bytes() == b"original bytes" for path in unrelated)

    # A package-directory symlink must not make the cleanup follow files outside venv-nb.
    external = tmp_path / "other browser"
    browser.rename(external)
    browser.symlink_to(external, target_is_directory=True)
    (external / "action_fixture.py").write_bytes(b"outside venv")
    bootstrap()
    assert (external / "action_fixture.py").read_bytes() == b"outside venv"
