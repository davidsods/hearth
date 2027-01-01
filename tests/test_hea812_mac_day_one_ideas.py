"""Drive the native chat and its sandboxed Python helper with synthetic Mail."""

import json
import os
import shlex
import shutil
import subprocess
import sys

import pytest
import yaml

from test_hea506_mac_workspace import (  # noqa: F401  # shared Mac fixtures
    ROOT,
    privacy_history_mac_runner,
    requires_swift,
    workspace_host,
)


@requires_swift
@pytest.mark.timeout(240)
def test_empty_mac_chat_offers_scoped_drafts_only_with_opt_in(privacy_history_mac_runner, workspace_host, tmp_path):
    _, binary, guards = workspace_host
    # Match the workspace checks that launch AppKit without a synthetic app bundle.
    executable = shutil.copy2(binary, tmp_path / "workspace-check")
    case = yaml.safe_load((ROOT / "evals/features/hea812-mac-day-one-ideas-opt-in.yaml").read_text())["cases"][0]
    metadata = case["metadata"]
    mail = metadata["mac_day_one_ideas"]["mail"]
    support = tmp_path / "profile"
    python = support / "venv-nb/bin/python"
    python.parent.mkdir(parents=True)
    fixture = tmp_path / "mail.py"
    fixture.write_text(f"""
import datetime
import os
from pathlib import Path
import select
import sys

sys.path.insert(0, {str(ROOT / "hearth-nb/src")!r})
from hearth_nb.__main__ import main
from hearth_nb.mail import runtime

class Mail(runtime.FakeMailBackend):
    def list_recent(self, **kwargs):
        result = super().list_recent(**kwargs)
        root = Path.cwd()
        if (root / "hold").exists():
            (root / "hold").unlink()
            with os.fdopen(os.open(root / "release", os.O_RDWR), "rb", buffering=0) as gate:
                (root / "pending").touch()
                if not select.select([gate], [], [], 8)[0]:
                    raise TimeoutError("Native verification did not release Mail")
                gate.read(1)
            (root / "released").touch()
        with (root / "reads").open("a") as reads:
            print(kwargs["mailbox"], file=reads)
        return result

now = datetime.datetime.now(datetime.timezone.utc).isoformat()
runtime.set_mail_backend_for_tests(Mail(tuple(
    runtime.MailMessageRow(str(index), "Synthetic Sender", subject, now, mailbox=box)
    for index, (subject, box) in enumerate({mail!r}.items())
)))
assert sys.argv[1:] == ["-m", "hearth_nb", "mac-check"], sys.argv
sys.argv = sys.argv[2:]
main()
""")
    python.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fixture))} \"$@\"\n")
    python.chmod(0o700)
    os.mkfifo(support / "release")
    subprocess.run([
        str(executable), "day-one-ideas", str(support), str(guards), sys.executable, metadata["flag"],
        json.dumps(mail),
    ], check=True, timeout=55, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path),
        "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    })
