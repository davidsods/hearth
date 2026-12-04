#!/usr/bin/env bash
# Install download defaults — keep in sync with src/hearth_daemon/download_config.py (tests enforce).
# shellcheck shell=bash
HEARTH_DOWNLOAD_BASE_DEFAULT="https://github.com/davidsods/hearth/releases/download"
HEARTH_DEFAULT_RELEASE_TAG="hearth-v0.7.10"
HEARTH_APP_MARKETING_VERSION="0.7.10"

hearth_release_zip_name() {
  printf 'Hearth-%s.zip' "${HEARTH_APP_MARKETING_VERSION:-0.7.10}"
}

hearth_release_asset_url_from_defaults() {
  local base tag
  base="${HEARTH_DOWNLOAD_BASE:-${HEARTH_DOWNLOAD_BASE_DEFAULT}}"
  base="${base%/}"
  tag="${HEARTH_RELEASE_TAG:-${HEARTH_DEFAULT_RELEASE_TAG}}"
  printf '%s/%s/%s' "${base}" "${tag}" "$(hearth_release_zip_name)"
}

hearth_release_asset_url() {
  if python3 -c "import hearth_daemon.download_config" >/dev/null 2>&1; then
    PYTHONPATH="${HEARTH_PYTHONPATH:-${PWD}/src}" python3 -c "from hearth_daemon.download_config import release_asset_url; print(release_asset_url())"
    return
  fi
  hearth_release_asset_url_from_defaults
}