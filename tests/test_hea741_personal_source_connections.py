"""Drive the Mac Connections screen with synthetic OS permission responses."""

import json
import subprocess

import pytest
import yaml

from test_hea555_connections_ax import ROOT
from test_hea555_connections_ax import connections_binary as connections_binary
from test_hea555_connections_ax import pytestmark as pytestmark


@pytest.mark.timeout(240)
def test_hea741_contacts_and_notes_connect_independently(tmp_path, connections_binary):
    dataset = ROOT / "evals/features/hea741-connections-contacts-notes.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    subprocess.run([str(connections_binary), str(tmp_path)], input=json.dumps({
        "title": case["inputs"]["prompt"],
        "reply": case["metadata"]["mock_reply"],
        "personalSources": case["metadata"]["personal_sources"],
    }), text=True, check=True, timeout=35, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
    })
