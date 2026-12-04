"""Checked-in release version, tag default, and zip asset name must agree."""

from __future__ import annotations

import re
from pathlib import Path

from hearth_daemon.download_config import (
    DEFAULT_RELEASE_TAG,
    MARKETING_VERSION,
    release_zip_name,
)

REPO = Path(__file__).resolve().parents[1]


def test_python_defaults_tag_matches_marketing_version() -> None:
    assert DEFAULT_RELEASE_TAG == f"hearth-v{MARKETING_VERSION}"


def test_shell_download_defaults_match_python() -> None:
    text = (REPO / "scripts/lib/hearth-download-defaults.sh").read_text(encoding="utf-8")
    assert f'HEARTH_DEFAULT_RELEASE_TAG="{DEFAULT_RELEASE_TAG}"' in text
    assert f'HEARTH_APP_MARKETING_VERSION="{MARKETING_VERSION}"' in text


def test_info_plist_matches_marketing_version() -> None:
    plist = (REPO / "HearthApp/Hearth/Info.plist").read_text(encoding="utf-8")
    assert f"<string>{MARKETING_VERSION}</string>" in plist


def test_xcodeproj_marketing_version_matches() -> None:
    pbx = (REPO / "HearthApp/Hearth.xcodeproj/project.pbxproj").read_text(encoding="utf-8")
    matches = re.findall(r"MARKETING_VERSION = ([0-9]+\.[0-9]+\.[0-9]+);", pbx)
    assert matches
    assert set(matches) == {MARKETING_VERSION}


def test_release_zip_name_matches_marketing_version() -> None:
    assert release_zip_name() == f"Hearth-{MARKETING_VERSION}.zip"


def test_macos_release_workflow_derives_version_from_tag() -> None:
    text = (REPO / ".github/workflows/macos-app-release.yml").read_text(encoding="utf-8")
    assert "Resolve marketing version from tag" in text
    assert "hearth-v([0-9]+" in text
    assert "steps.version.outputs.marketing_version" in text
    assert "steps.version.outputs.zip_name" in text