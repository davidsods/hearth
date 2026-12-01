"""Sparkle feed and GitHub release constants (single source of truth for docs + CI)."""

from __future__ import annotations

GITHUB_REPO = "davidsods/hearth"

# GitHub Pages when enabled: Settings → Pages → Branch main, folder /docs
SPARKLE_APPCAST_FEED_URL = f"https://davidsods.github.io/{GITHUB_REPO.split('/')[-1]}/appcast.xml"

# Committed appcast copy (also attached to each GitHub Release)
SPARKLE_APPCAST_REPO_PATH = "docs/appcast.xml"

# Release ZIP name pattern: Hearth-{marketing_version}.zip
RELEASE_ZIP_BASENAME = "Hearth"