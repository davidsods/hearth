"""Public install download URLs (HEARTH_DOWNLOAD_BASE) — no secrets embedded."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

from hearth_daemon.release_config import GITHUB_RELEASES_REPO, RELEASE_ZIP_BASENAME

# Bump with each published macOS app release (keep in sync with Info.plist + install defaults).
MARKETING_VERSION = "0.7.8"
DEFAULT_RELEASE_TAG = "hearth-v0.7.8"

# Default host path segment only; David may point HEARTH_DOWNLOAD_BASE elsewhere (HEA-32).
DEFAULT_DOWNLOAD_BASE = f"https://github.com/{GITHUB_RELEASES_REPO}/releases/download"

PUBLIC_RELEASES_LATEST_API = (
    f"https://api.github.com/repos/{GITHUB_RELEASES_REPO}/releases/latest"
)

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


def _github_api_get_json(url: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "hearth-install",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read()
    parsed = json.loads(data.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object from {url}")
    return parsed


def latest_public_release_info() -> tuple[str, str, str]:
    """Return (tag_name, zip_basename, browser_download_url) from the public releases repo."""
    payload = _github_api_get_json(PUBLIC_RELEASES_LATEST_API)
    tag = str(payload.get("tag_name", "")).strip()
    if not tag:
        raise ValueError("releases/latest returned no tag_name")
    prefix = f"{RELEASE_ZIP_BASENAME}-"
    for asset in payload.get("assets", []):
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name", ""))
        if name.startswith(prefix) and name.endswith(".zip"):
            url = str(asset.get("browser_download_url", "")).strip()
            if url:
                return tag, name, url
    raise ValueError(
        f"releases/latest for {GITHUB_RELEASES_REPO} has no {prefix}*.zip asset "
        f"(tag={tag})"
    )


def resolve_public_download_url(
    *,
    tag: str | None = None,
    base: str | None = None,
) -> str:
    """Resolve a curl-able URL; uses releases/latest when tag is unset or 'latest'."""
    t = (tag if tag is not None else release_tag()).strip()
    if not t or t.lower() == "latest":
        _tag, _name, url = latest_public_release_info()
        return url
    return release_asset_url(tag=t, base=base)