"""Drive Stop and check reconciliation through the native workspace and the Mac helper."""

import os
import subprocess
import sys

from test_hea559_stop_reply import ROOT, pytestmark, stop_reply_checks


def test_stop_with_checks_on(stop_reply_checks, tmp_path):
    binary, guards = stop_reply_checks
    subprocess.run(
        [str(binary), str(tmp_path), sys.executable, str(guards), "checks-on"],
        check=True,
        timeout=40,
        env={
            "HOME": str(tmp_path),
            "CFFIXED_USER_HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": os.pathsep.join(str(ROOT / path) for path in ("hearth-nb/src", "hearth-nb-dev/src")),
        },
    )
