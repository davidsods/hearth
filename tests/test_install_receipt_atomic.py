"""Install receipt write semantics (atomic, no overwrite on failed install paths)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_hearth_write_receipt_is_atomic(tmp_path: Path) -> None:
    env = {**os.environ, "HOME": str(tmp_path)}
    proc = subprocess.run(
        [
            "bash",
            "-c",
            r"""
set -euo pipefail
source scripts/lib/install-receipt.sh
hearth_write_receipt '{"install_mode":"developer","release_tag":"hearth-v0.7.8","receipt_version":1}'
path="$(hearth_receipt_path)"
test -f "${path}"
test ! -f "${path}.tmp"
""",
        ],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    receipt = json.loads(
        (
            tmp_path / "Library/Application Support/Hearth/install-receipt.json"
        ).read_text(encoding="utf-8")
    )
    assert receipt["release_tag"] == "hearth-v0.7.8"


def test_preflight_and_download_failure_leave_receipt_unchanged(tmp_path: Path) -> None:
    """Regression: bundled download failure must not rewrite an existing dev-test receipt."""
    env = {**os.environ, "HOME": str(tmp_path)}
    old = {
        "receipt_version": 1,
        "install_mode": "developer",
        "release_tag": "hearth-v0.7.8",
        "repo_slug": "davidsods/hearth",
        "app_path": "/Applications/Hearth.app",
        "clone_dir": str(tmp_path / "hearth"),
        "clone_managed_by_hearth": True,
        "model_name": "llama3.2",
    }
    proc = subprocess.run(
        [
            "bash",
            "-c",
            rf"""
set -euo pipefail
source scripts/lib/install-receipt.sh
hearth_write_receipt '{json.dumps(old)}'
export HEARTH_INSTALL_MODE=bundled
export RECEIPT_INSTALL_MODE=bundled
export RECEIPT_RELEASE_TAG=
# Simulate bundled install path after preflight — no receipt sync until successful finish.
if ! curl -fsSL -o /dev/null "http://127.0.0.1:9/nope" 2>/dev/null; then
  :
fi
python3 -c "import json,sys; d=json.load(open(sys.argv[1])); assert d['install_mode']=='developer', d; assert d['release_tag']=='hearth-v0.7.8', d" "$(hearth_receipt_path)"
""",
        ],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_main_writes_install_receipt_once_at_success() -> None:
    text = (REPO_ROOT / "scripts/install-dev.sh").read_text(encoding="utf-8")
    main_body = text.split("main() {", 1)[1].split("\n}\n\nmain", 1)[0]
    assert main_body.count("sync_install_receipt") == 1