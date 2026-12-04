"""Public install download URLs (HEARTH_DOWNLOAD_BASE) — no secrets embedded."""

from __future__ import annotations

import os

from hearth_daemon.release_config import GITHUB_REPO, RELEASE_ZIP_BASENAME

# Bump with each published macOS app release (keep in sync with Info.plist + install defaults).
MARKETING_VERSION = "0.7.10"
DEFAULT_RELEASE_TAG = "hearth-v0.7.10"

# Default host path segment only; David may point HEARTH_DOWNLOAD_BASE elsewhere (HEA-32).
DEFAULT_DOWNLOAD_BASE = f"https://github.com/{GITHUB_REPO}/releases/download"

ENV_DOWNLOAD_BASE = "HEARTH_DOWNLOAD_BASE"
ENV_RELEASE_TAG = "HEARTH_RELEASE_TAG"
ENV_MARKETING_VERSION = "HEARTH_APP_MARKETING_VERSION"


def download_base() -> str:
    return os.environ.get(ENV_DOWNLOAD_BASE, DEFAULT_DOWNLOAD_BASE).rstrip("/")


def release_tag() -> str:
    return os.environ.get(ENV_RELEASE_TAG, DEFAULT_RELEASE_TAG)


def marketing_version() -> str:
    return os.environ.get(ENV_MARKETING_VERSION, MARKETING_VERSION)


def release_zip_name(version: str | None = None) -> str:
    ver = version or marketing_version()
    return f"{RELEASE_ZIP_BASENAME}-{ver}.zip"


def release_asset_url(
    *,
    tag: str | None = None,
    base: str | None = None,
    version: str | None = None,
) -> str:
    """Direct URL to the Hearth.app release zip (no auth when the host is public)."""
    b = (base or download_base()).rstrip("/")
    t = tag or release_tag()
    return f"{b}/{t}/{release_zip_name(version)}"