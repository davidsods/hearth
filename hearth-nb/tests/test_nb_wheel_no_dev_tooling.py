"""HEA-238: shipped hearth-nb wheel must not bundle eval or round-trip tooling."""

from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_NB_ROOT = _REPO / "hearth-nb"

_FORBIDDEN_PREFIXES = (
    "hearth_nb/eval/",
    "hearth_nb/test_quality/",
    "hearth_nb_dev/",
)

_FORBIDDEN_SUBSTRINGS = (
    "telegram_roundtrip",
    "ci_check_sha",
    "post_verify_results",
    "mac_verify_",
)


def test_hearth_nb_wheel_excludes_dev_tooling(tmp_path: Path) -> None:
    wheel = tmp_path / "hearth-nb.whl"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            str(_NB_ROOT),
            "--no-deps",
            "-w",
            str(tmp_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    built = next(tmp_path.glob("hearth_nb-*.whl"))
    with zipfile.ZipFile(built) as zf:
        names = zf.namelist()
    hits: list[str] = []
    for name in names:
        if any(name.startswith(p) for p in _FORBIDDEN_PREFIXES):
            hits.append(name)
        if any(sub in name for sub in _FORBIDDEN_SUBSTRINGS):
            hits.append(name)
    assert not hits, "dev tooling paths in hearth-nb wheel:\n" + "\n".join(sorted(hits))