#!/usr/bin/env bash
# Install download defaults — keep in sync with src/hearth_daemon/download_config.py (tests enforce).
# shellcheck shell=bash
HEARTH_DOWNLOAD_BASE_DEFAULT="https://github.com/davidsods/hearth-releases/releases/download"
HEARTH_PUBLIC_RELEASES_REPO="${HEARTH_PUBLIC_RELEASES_REPO:-davidsods/hearth-releases}"
HEARTH_DEFAULT_RELEASE_TAG="hearth-v0.7.8"
HEARTH_APP_MARKETING_VERSION="0.7.8"

hearth_release_zip_name() {
  printf 'Hearth-%s.zip' "${HEARTH_APP_MARKETING_VERSION:-0.7.8}"
}

hearth_release_asset_url_from_defaults() {
  local base tag
  base="${HEARTH_DOWNLOAD_BASE:-${HEARTH_DOWNLOAD_BASE_DEFAULT}}"
  base="${base%/}"
  tag="${HEARTH_RELEASE_TAG:-${HEARTH_DEFAULT_RELEASE_TAG}}"
  printf '%s/%s/%s' "${base}" "${tag}" "$(hearth_release_zip_name)"
}

hearth_public_latest_release_tag() {
  local api
  api="https://api.github.com/repos/${HEARTH_PUBLIC_RELEASES_REPO}/releases/latest"
  curl -fsSL \
    -H "Accept: application/vnd.github+json" \
    -H "X-GitHub-Api-Version: 2022-11-28" \
  "${api}" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("tag_name",""))'
}

hearth_public_latest_zip_url() {
  if python3 -c "import hearth_daemon.download_config" >/dev/null 2>&1; then
    PYTHONPATH="${HEARTH_PYTHONPATH:-${PWD}/src}" python3 -c "from hearth_daemon.download_config import resolve_public_download_url; print(resolve_public_download_url())"
    return
  fi
  local api
  api="https://api.github.com/repos/${HEARTH_PUBLIC_RELEASES_REPO}/releases/latest"
  curl -fsSL \
    -H "Accept: application/vnd.github+json" \
    -H "X-GitHub-Api-Version: 2022-11-28" \
    "${api}" | python3 -c '
import json, sys
data = json.load(sys.stdin)
for a in data.get("assets", []):
    n = a.get("name", "")
    if n.startswith("Hearth-") and n.endswith(".zip"):
        print(a.get("browser_download_url", ""))
        sys.exit(0)
sys.exit(1)
'
}

hearth_resolve_public_download_url() {
  local tag="${HEARTH_RELEASE_TAG:-}"
  if [[ -z "${tag}" || "${tag}" == "latest" ]]; then
    hearth_public_latest_zip_url
    return
  fi
  hearth_release_asset_url_from_defaults
}

hearth_release_asset_url() {
  if python3 -c "import hearth_daemon.download_config" >/dev/null 2>&1; then
    PYTHONPATH="${HEARTH_PYTHONPATH:-${PWD}/src}" python3 -c "
from hearth_daemon.download_config import resolve_public_download_url
import os
print(resolve_public_download_url(tag=os.environ.get('HEARTH_RELEASE_TAG')))
"
    return
  fi
  hearth_resolve_public_download_url
}