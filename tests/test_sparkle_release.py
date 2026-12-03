"""Sparkle appcast feed URL and appcast.xml structure (no macOS build required)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from hearth_daemon.release_config import (
    GITHUB_RELEASES_REPO,
    SPARKLE_APPCAST_FEED_URL,
    SPARKLE_APPCAST_REPO_PATH,
)

ROOT = Path(__file__).resolve().parents[1]
AUTUPDATE_SWIFT = ROOT / "HearthApp" / "Hearth" / "AutoUpdateController.swift"
APPCAST = ROOT / SPARKLE_APPCAST_REPO_PATH


def test_feed_url_matches_swift_stub() -> None:
    text = AUTUPDATE_SWIFT.read_text(encoding="utf-8")
    assert SPARKLE_APPCAST_FEED_URL in text
    assert "hearth.example.com" not in text
    assert GITHUB_RELEASES_REPO.replace("/", "") in SPARKLE_APPCAST_FEED_URL.replace("/", "")
    assert "raw.githubusercontent.com" in SPARKLE_APPCAST_FEED_URL


def test_appcast_xml_parses() -> None:
    tree = ET.parse(APPCAST)
    channel = tree.getroot().find("channel")
    assert channel is not None
    title = channel.find("title")
    assert title is not None and title.text == "Hearth"