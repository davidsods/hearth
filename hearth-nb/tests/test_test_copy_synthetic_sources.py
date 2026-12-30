"""Exercise the test installer and its read-only inbox command with synthetic data."""

from __future__ import annotations

import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "evals/fixtures/mail/hea99-mailbox.json"


def test_installer_seals_synthetic_mailbox_before_signing(tmp_path):
    rig = runpy.run_path(str(ROOT / "tests/test_install_side_by_side_test_app.py"))["Rig"](tmp_path)
    source = rig.origin / FIXTURE.relative_to(ROOT)
    source.parent.mkdir(parents=True)
    source.write_bytes(FIXTURE.read_bytes())
    rig.commit("Include the synthetic mailbox")
    resource = "Contents/Resources/hea99-mailbox.json"
    signer = rig.bin / "codesign"
    signer.write_text(signer.read_text().replace(
        'echo "sign:$(grep',
        f'if [ -f "$target/{resource}" ]; then cp "$target/{resource}" "$HOME/sealed-mailbox"; fi\n'
        '      echo "sign:$(grep',
        1,
    ))
    result = rig.run()
    assert result.returncode == 0, result.stderr
    assert (rig.home / "sealed-mailbox").read_bytes() == FIXTURE.read_bytes()
    assert (rig.app / resource).read_bytes() == FIXTURE.read_bytes()


@pytest.mark.parametrize("state", ["seeded", "missing", "invalid", "substituted", "linked-file", "linked-directory"])
def test_recent_inbox_reads_only_the_seeded_synthetic_mailbox(tmp_path, state):
    support = tmp_path / "Hearth Test"
    support.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_mail = outside / "mailbox.json"
    outside_mail.write_bytes(FIXTURE.read_bytes())
    mailbox_dir = support / "synthetic-mail"
    mailbox = mailbox_dir / "mailbox.json"
    if state == "linked-directory":
        mailbox_dir.symlink_to(outside, target_is_directory=True)
    else:
        mailbox_dir.mkdir()
        if state == "seeded":
            mailbox.write_bytes(FIXTURE.read_bytes())
        elif state == "invalid":
            mailbox.write_text("{", encoding="utf-8")
        elif state == "substituted":
            mailbox.write_bytes(FIXTURE.read_bytes().replace(b"Q4 deck review", b"Other mailbox"))
        elif state == "linked-file":
            mailbox.symlink_to(outside_mail)

    env = {
        "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "PYTHONPATH": str(ROOT / "hearth-nb/src"), "HEARTH_NB_MAIL_FIXTURE": str(outside_mail),
        "PATH": os.defpath,
    }
    result = subprocess.run(
        [sys.executable, "-B", "-m", "hearth_nb.mail.fixture", "recent-inbox", str(FIXTURE)],
        cwd=support, env=env, capture_output=True, text=True, timeout=10, check=True,
    )
    if state == "seeded":
        assert result.stdout.startswith("Recent sample inbox messages:\n")
        assert "Samantha Lee <samantha@example.com> — Offsite" in result.stdout
        assert "Sam Chen <sam@example.com> — Q4 deck review" in result.stdout
        assert result.stdout.index("Offsite") < result.stdout.index("Q4 deck review")
        assert mailbox.read_bytes() == FIXTURE.read_bytes()
    else:
        assert result.stdout.strip() == "Mail is not connected"
    assert outside_mail.read_bytes() == FIXTURE.read_bytes()
    assert not (support / "mail_fixture_outbox.json").exists()
