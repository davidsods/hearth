"""Verify native chat copy actions with the HEA-774 synthetic feature cases."""

import shutil
import sys

import pytest

from test_mac_draft_clipboard import run_copy_draft_checks


@pytest.mark.timeout(240)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
def test_hea774_copy_draft(tmp_path):
    run_copy_draft_checks(tmp_path)
