"""Mac verify script presence (CI does not run on a real Mac)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# Top-level scripts invoked directly (not sourced from scripts/lib).
RUNNABLE_SHELL_SCRIPTS = [
    "scripts/ci-bundled-daemon-smoke.sh",
    "scripts/ci-bundled-nb-smoke.sh",
    "scripts/hearth-nb-bootstrap-bundled.sh",
    "scripts/hearth-sync-nb-launch-agent.sh",
    "scripts/ci-check-sha.sh",
    "scripts/ci-verify-notice-packaging.sh",
    "scripts/e2e-dev.sh",
    "scripts/hearth-daemon-bootstrap-bundled.sh",
    "scripts/hearth-daemon-bootstrap.sh",
    "scripts/hearth-eval.sh",
    "scripts/hearth-first-run-check.sh",
    "scripts/hearth-mac-verify.sh",
    "scripts/hearth-status-check.sh",
    "scripts/hearth-sync-launch-agent.sh",
    "scripts/hearth-telegram-e2e.sh",
    "scripts/install-dev.sh",
    "scripts/license-check.sh",
    "scripts/mac-verify-preflight.sh",
    "scripts/package-bundled-daemon.sh",
    "scripts/post-merge-verify.sh",
    "scripts/uninstall-dev.sh",
]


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


def test_runnable_shell_scripts_are_executable_in_git() -> None:
    for rel in RUNNABLE_SHELL_SCRIPTS:
        path = REPO / rel
        assert path.is_file(), rel
        mode = stat.S_IMODE(os.stat(path).st_mode)
        assert mode & stat.S_IXUSR, f"{rel} must be executable (mode {oct(mode)})"


def test_macos_build_compiles_tg_swift() -> None:
    workflow = REPO / ".github/workflows/macos-build.yml"
    text = workflow.read_text(encoding="utf-8")
    assert "build-tg-tools.sh" in text
    assert "scripts/tg/**" in text


def test_mac_verify_checks_ollama_context() -> None:
    text = (REPO / "scripts/hearth-mac-verify.sh").read_text(encoding="utf-8")
    assert "modelfile_num_ctx" in text
    assert "num_ctx is still 4096" in text
