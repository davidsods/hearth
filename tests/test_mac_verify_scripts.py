"""Mac verify script presence (CI does not run on a real Mac)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_mac_verify_script_tree_exists() -> None:
    required = [
        "scripts/post-merge-verify.sh",
        "scripts/com.hearth.post-merge-verify.plist.template",
        "scripts/hearth-mac-verify.sh",
        "scripts/hearth-first-run-check.sh",
        "scripts/mac-verify-preflight.sh",
        "scripts/hearth-sync-launch-agent.sh",
        "scripts/hearth-telegram-e2e.sh",
        "scripts/hearth-eval.sh",
        "scripts/lib/build-tg-tools.sh",
        "scripts/tg/tg-drive.swift",
        "scripts/tg/tg-ax.swift",
        "scripts/tg/hearth-preflight.swift",
        "docs/TESTING.md",
    ]
    for rel in required:
        path = REPO / rel
        assert path.is_file(), f"missing {rel}"
        if rel.endswith(".sh"):
            text = path.read_text(encoding="utf-8")
            assert text.startswith("#!/usr/bin/env bash"), rel


def test_macos_build_compiles_tg_swift() -> None:
    workflow = REPO / ".github/workflows/macos-build.yml"
    text = workflow.read_text(encoding="utf-8")
    assert "build-tg-tools.sh" in text
    assert "scripts/tg/**" in text