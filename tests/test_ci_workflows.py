"""CI workflow constraints (minute budget)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_ci_skips_drafts_and_docs() -> None:
    text = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "github.event_name" in text
    assert (
        "group: ${{ github.workflow }}-${{ github.event_name }}-${{ github.ref }}"
        in text
    )
    assert "cancel-in-progress: ${{ github.ref != 'refs/heads/main' }}" in text
    assert "cursor/**" in text
    assert "dlsotir/**" in text
    assert "draft == false" in text
    assert "paths-ignore:" in text
    assert "docs/**" in text


def test_macos_build_agent_branches_use_pull_request_only() -> None:
    """Paid macOS minutes: agent branches get the stub via pull_request, not push."""
    text = (REPO / ".github/workflows/macos-build.yml").read_text(encoding="utf-8")
    assert "cursor/**" not in text
    assert "dlsotir/**" not in text
    assert "branches: [main]" in text
    assert "pull_request:" in text
    assert "github.event_name" in text


def test_macos_build_pr_stub_and_build_mac_label() -> None:
    text = (REPO / ".github/workflows/macos-build.yml").read_text(encoding="utf-8")
    assert "dorny/paths-filter" in text
    assert "xcodebuild-skipped" in text
    assert 'name: Xcode Release build (adhoc)' in text
    assert text.count("name: Xcode Release build (adhoc)") >= 2
    assert "build-tg-tools.sh" in text
    assert "scripts/tg/**" in text
    assert "build-mac" in text
    assert "cursor[bot]" in text
    assert "real_macos" in text
    assert "refs/heads/main" in text
    assert "codesign-hearth-app.sh" in text
    assert "codesign --verify --deep --strict" in text


def test_macos_release_dispatch_only() -> None:
    text = (REPO / ".github/workflows/macos-app-release.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in text
    assert "hearth-v*" not in text
    assert "    tags:" not in text


def test_ci_no_push_only_job_gates() -> None:
    """Agent-branch push must not enable push-only publish/secret paths."""
    text = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "github.event_name == 'push'" not in text
    assert 'github.event_name == "push"' not in text
    assert "write-baseline" not in text
    assert "upload-artifact" not in text


def test_ci_pytest_includes_hermetic_e2e_on_push() -> None:
    ci = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "push:" in ci
    assert "- main" in ci
    assert "cursor/**" in ci
    assert "python -m pytest" in ci
    assert (REPO / "tests/e2e/test_daemon_roundtrip.py").is_file()
    # paths-ignore applies to docs/markdown only — tests/e2e changes still trigger this job on push to main.
    assert "docs/**" in ci