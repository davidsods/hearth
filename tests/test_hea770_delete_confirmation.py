"""Run the native Settings confirmation against synthetic Hearth stores."""

import json
import subprocess

import yaml


def check_delete_confirmation(binary, dataset, tmp_path):
    metadata = yaml.safe_load(dataset.read_text())["cases"][0]["metadata"]
    support = "Library/Application Support/Hearth"
    removed = metadata.get("removed", [f"{support}/local-chat-v3.json"])
    preserved = metadata.get("preserved", [])
    payload = metadata["mock_reply"].encode()
    for relative in removed + preserved:
        store = tmp_path / relative
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_bytes(payload)

    fixture = tmp_path / "confirmation.json"
    fixture.write_text(json.dumps({
        "flag": metadata["flag"],
        "reply": metadata["mock_reply"],
        "invalidConfirmations": metadata["invalid_confirmations"],
        "removed": removed,
        "preserved": preserved,
    }))
    result = subprocess.run(
        [str(binary), "delete-confirmation", str(fixture), str(tmp_path / support), str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=35, env={
            "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
            "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
        },
    )
    assert result.returncode == 0, result.stderr
    remaining = [relative for relative in removed if (tmp_path / relative).exists()]
    assert not remaining, f"Reset left owned stores behind: {remaining}"
    for relative in preserved:
        assert (tmp_path / relative).read_bytes() == payload
