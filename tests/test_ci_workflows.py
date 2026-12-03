"""CI workflow constraints (minute budget)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_ci_skips_drafts_and_docs() -> None:
    text = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "cancel-in-progress: true" in text
    assert "draft == false" in text
    assert "paths-ignore:" in text
    assert "docs/**" in text


def test_macos_build_has_skip_job_and_path_filter() -> None:
    text = (REPO / ".github/workflows/macos-build.yml").read_text(encoding="utf-8")
    assert "dorny/paths-filter" in text
    assert "xcodebuild-skipped" in text
    assert 'name: Xcode Release build (adhoc)' in text
    assert text.count("name: Xcode Release build (adhoc)") >= 2
    assert "build-tg-tools.sh" in text
    assert "scripts/tg/**" in text
    assert "src/**" not in text
    assert "draft == false" in text