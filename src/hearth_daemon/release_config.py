"""Sparkle feed and GitHub release constants (single source of truth for docs + CI)."""

from __future__ import annotations

# Private application source (never publish source trees to the releases repo).
GITHUB_REPO = "davidsods/hearth"

# Public releases-only repository (ZIP + appcast assets; README only — no source).
GITHUB_RELEASES_REPO = "davidsods/hearth-releases"

# Raw appcast on the public releases repo main branch (no GitHub Pages required).
SPARKLE_APPCAST_FEED_URL = (
    f"https://raw.githubusercontent.com/{GITHUB_RELEASES_REPO}/main/appcast.xml"
)

# Committed appcast copy in the private repo (CI working copy; mirrored to hearth-releases).
SPARKLE_APPCAST_REPO_PATH = "docs/appcast.xml"

# Release ZIP name pattern: Hearth-{marketing_version}.zip
RELEASE_ZIP_BASENAME = "Hearth"