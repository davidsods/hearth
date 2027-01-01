"""Run the HEA-770 native Settings check against synthetic data."""

import json
import subprocess

import yaml


def check_delete_confirmation(binary, dataset, tmp_path):
    metadata = yaml.safe_load(dataset.read_text())["cases"][0]["metadata"]
    fixture = tmp_path / "confirmation.json"
    fixture.write_text(json.dumps({
        "flag": metadata["flag"],
        "reply": metadata["mock_reply"],
        "invalidConfirmations": metadata["invalid_confirmations"],
    }))
    data = tmp_path / "synthetic-chat.txt"
    data.write_text(metadata["mock_reply"], encoding="utf-8")
    result = subprocess.run(
        [str(binary), "delete-confirmation", str(fixture), str(data)],
        cwd=tmp_path, capture_output=True, text=True, timeout=35, env={
            "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
            "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
        },
    )
    assert result.returncode == 0, result.stderr
    assert not data.exists()
