"""HEARTH_DOWNLOAD_BASE and release asset URL helpers."""

from __future__ import annotations

from hearth_daemon.download_config import (
    DEFAULT_DOWNLOAD_BASE,
    DEFAULT_RELEASE_TAG,
    MARKETING_VERSION,
    release_asset_url,
    release_zip_name,
)


def test_release_zip_name_matches_info_plist():
    assert release_zip_name() == f"Hearth-{MARKETING_VERSION}.zip"


def test_default_release_asset_url():
    url = release_asset_url()
    assert url == f"{DEFAULT_DOWNLOAD_BASE}/{DEFAULT_RELEASE_TAG}/Hearth-{MARKETING_VERSION}.zip"
    assert "token" not in url.lower()
    assert "@" not in url


def test_shell_defaults_match_python(monkeypatch):
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    defaults = (root / "scripts/lib/hearth-download-defaults.sh").read_text(encoding="utf-8")
    assert f'HEARTH_DOWNLOAD_BASE_DEFAULT="{DEFAULT_DOWNLOAD_BASE}"' in defaults
    assert f'HEARTH_DEFAULT_RELEASE_TAG="{DEFAULT_RELEASE_TAG}"' in defaults
    assert f'HEARTH_APP_MARKETING_VERSION="{MARKETING_VERSION}"' in defaults

    monkeypatch.delenv("HEARTH_DOWNLOAD_BASE", raising=False)
    monkeypatch.setenv("HEARTH_DOWNLOAD_BASE", "https://cdn.example.test/hearth")
    monkeypatch.setenv("HEARTH_RELEASE_TAG", "hearth-v9.9.9")
    assert release_asset_url() == "https://cdn.example.test/hearth/hearth-v9.9.9/Hearth-0.7.10.zip"