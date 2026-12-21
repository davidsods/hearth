#!/usr/bin/env bash
# shellcheck shell=bash disable=SC2034
# Shared install receipt helpers for install-dev.sh / uninstall-dev.sh.
# Receipt format version 1 — JSON at Application Support/Hearth/install-receipt.json

HEARTH_RECEIPT_VERSION=1
HEARTH_RECEIPT_REL="${HEARTH_RECEIPT_REL:-Library/Application Support/Hearth/install-receipt.json}"
HEARTH_INSTALLER_MARKER=".hearth-installer-managed"
HEARTH_TOKEN_PRESERVE_PATH="${HEARTH_TELEGRAM_TOKEN_FILE:-${HOME}/.hearth/telegram-bot-token}"
HEARTH_TELEGRAM_VAULT_PATH="${HOME}/Library/Application Support/Hearth/secrets/telegram-bot-token"
HEARTH_INSTALL_STATE_REL="${HEARTH_INSTALL_STATE_REL:-Library/Application Support/Hearth/install-state.json}"
HEARTH_INSTALL_STATE_VERSION=1
readonly HEARTH_PROTECTED_SUPPORT="/Library/Application Support/Hearth"

hearth_data_protection_requested() {
  local flag="${HEARTH_NB_KEYCHAIN_DATA_PROTECTION:-}"
  flag="${flag#"${flag%%[![:space:]]*}"}"
  flag="${flag%"${flag##*[![:space:]]}"}"
  case "${flag}" in
    1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]|[Oo][Nn]) return 0 ;;
    *) return 1 ;;
  esac
}

safe_removal_path() {
  local path="$1"
  [[ "${path}" == /* && "${path}/" != *//* && "${path}/" != */../* && "${path}/" != */./* ]] || return 1
  while [[ -n "${path}" ]]; do
    [[ ! -L "${path}" ]] || return 1
    path="${path%/*}"
  done
}

hearth_app_path_is_safe() {
  local info="$1/Contents/Info.plist"
  [[ "$1" == *.app ]] && safe_removal_path "${info}" || return 1
  [[ ! -e "$1" ]] || { [[ -f "${info}" ]] && python3 -c 'import plistlib, sys; sys.exit(plistlib.load(open(sys.argv[1], "rb")).get("CFBundleIdentifier") != sys.argv[2])' \
    "${info}" "$2" 2>/dev/null; }
}

hearth_receipt_path() {
  printf '%s/%s' "${HOME}" "${HEARTH_RECEIPT_REL}"
}

# Write receipt JSON from bash associative data via python3 (always available on macOS).
hearth_write_receipt() {
  local receipt_path
  receipt_path="$(hearth_receipt_path)"
  mkdir -p "$(dirname "${receipt_path}")"
  python3 - "${receipt_path}" "$@" <<'PY'
import json, os, sys
from datetime import datetime, timezone
from pathlib import Path

dest = sys.argv[1]
payload = json.loads(sys.argv[2])
payload.setdefault("receipt_version", 1)
payload.setdefault("updated_at", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
dest_path = Path(dest)
dest_path.parent.mkdir(parents=True, exist_ok=True)
tmp = dest_path.with_name(f".{dest_path.name}.tmp.{os.getpid()}")
try:
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest_path)
except Exception:
    if tmp.exists():
        tmp.unlink(missing_ok=True)
    raise
PY
}

hearth_read_receipt() {
  local receipt_path
  receipt_path="$(hearth_receipt_path)"
  [[ -f "${receipt_path}" ]] || return 1
  python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))))' "${receipt_path}"
}

hearth_receipt_field() {
  local field="$1"
  local receipt_path
  receipt_path="$(hearth_receipt_path)"
  [[ -f "${receipt_path}" ]] || return 1
  python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get(sys.argv[2], ""))' "${receipt_path}" "${field}" 2>/dev/null
}

hearth_install_state_path() {
  printf '%s/%s' "${HOME}" "${HEARTH_INSTALL_STATE_REL}"
}

hearth_telegram_vault_repo_src() {
  printf '%s' "${HEARTH_VAULT_REPO:-${CLONE_DIR:-${HOME}/hearth}}"
}

hearth_telegram_vault_inline() {
  local subcmd="$1"
  python3 - "${subcmd}" <<'PY'
import os, stat, sys
from pathlib import Path

cmd = sys.argv[1]
home = Path.home()
app = home / "Library/Application Support/Hearth"
vault = app / "secrets" / "telegram-bot-token"
legacy = home / ".hearth" / "telegram-bot-token"
env_path = app / ".env"


def read_token(path: Path):
    if not path.is_file():
        return None
    t = path.read_text(encoding="utf-8").strip()
    return t or None


def from_env():
    if not env_path.is_file():
        return None
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("HEARTH_TELEGRAM_BOT_TOKEN="):
            val = line.split("=", 1)[1].strip()
            return val or None
    return None


def save(tok: str) -> None:
    vault.parent.mkdir(parents=True, exist_ok=True)
    vault.write_text(tok.strip() + "\n", encoding="utf-8")
    vault.parent.chmod(stat.S_IRWXU)
    vault.chmod(stat.S_IRUSR | stat.S_IWUSR)


def configured() -> bool:
    return bool(read_token(vault) or read_token(legacy) or from_env())


if cmd == "migrate":
    if read_token(vault):
        raise SystemExit(0)
    tok = read_token(vault) or read_token(legacy) or from_env()
    if tok:
        save(tok)
elif cmd == "restore-env":
    tok = read_token(vault)
    if not tok:
        raise SystemExit(0)
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
    out, seen = [], False
    for line in lines:
        if line.strip().startswith("HEARTH_TELEGRAM_BOT_TOKEN="):
            out.append(f"HEARTH_TELEGRAM_BOT_TOKEN={tok}")
            seen = True
        else:
            out.append(line)
    if not seen:
        if out and out[-1].strip():
            out.append("")
        out.append(f"HEARTH_TELEGRAM_BOT_TOKEN={tok}")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    os.chmod(env_path, stat.S_IRUSR | stat.S_IWUSR)
elif cmd == "purge":
    if vault.is_file():
        vault.unlink()
    if vault.parent.is_dir() and not any(vault.parent.iterdir()):
        vault.parent.rmdir()
    if legacy.is_file():
        legacy.unlink()
elif cmd == "present":
    raise SystemExit(0 if configured() else 1)
elif cmd == "status-line":
    print(
        "Telegram: kept existing connection"
        if configured()
        else "Telegram: not configured yet (paste token in Welcome)"
    )
else:
    raise SystemExit(2)
PY
}

hearth_telegram_vault_py() {
  local subcmd="$1"
  local repo_src rc=0
  repo_src="$(hearth_telegram_vault_repo_src)"
  if [[ -d "${repo_src}/src/hearth_daemon" ]]; then
    PYTHONPATH="${repo_src}/src${PYTHONPATH:+:${PYTHONPATH}}" \
      python3 -m hearth_daemon.telegram_token_vault "${subcmd}" && return 0
  fi
  if python3 -m hearth_daemon.telegram_token_vault "${subcmd}" 2>/dev/null; then
    return 0
  fi
  hearth_telegram_vault_inline "${subcmd}"
}

hearth_telegram_token_present() {
  if [[ -f "${HEARTH_TELEGRAM_VAULT_PATH}" ]]; then
    local token
    token="$(tr -d '[:space:]' < "${HEARTH_TELEGRAM_VAULT_PATH}")"
    if [[ -n "${token}" ]]; then
      return 0
    fi
  fi
  if [[ -f "${HEARTH_TOKEN_PRESERVE_PATH}" ]]; then
    local token
    token="$(tr -d '[:space:]' < "${HEARTH_TOKEN_PRESERVE_PATH}")"
    if [[ -n "${token}" ]]; then
      return 0
    fi
  fi
  local env_file="${HOME}/Library/Application Support/Hearth/.env"
  [[ -f "${env_file}" ]] || return 1
  python3 - "${env_file}" <<'PY'
import sys
path = sys.argv[1]
for line in open(path, encoding="utf-8"):
    line = line.strip()
    if line.startswith("HEARTH_TELEGRAM_BOT_TOKEN="):
        val = line.split("=", 1)[1].strip()
        if val:
            raise SystemExit(0)
raise SystemExit(1)
PY
}

hearth_telegram_migrate_and_restore() {
  hearth_telegram_vault_py migrate || true
  hearth_telegram_vault_py restore-env >/dev/null 2>&1 || true
}

hearth_telegram_install_status() {
  hearth_telegram_vault_py status-line 2>/dev/null || printf '%s\n' "Telegram: not configured yet (paste token in Welcome)"
}

hearth_git_release_commit_sha() {
  local tag="$1"
  local clone_dir="$2"
  [[ -n "${tag}" && -d "${clone_dir}/.git" ]] || return 1
  git -C "${clone_dir}" rev-parse "${tag}^{commit}" 2>/dev/null
}

hearth_warn_if_release_app_behind_main() {
  local tag="${1:-}"
  local clone_dir="${2:-}"
  local repo_slug="${3:-davidsods/hearth}"
  [[ -n "${tag}" && -d "${clone_dir}/.git" ]] || return 0
  local release_sha main_sha
  git -C "${clone_dir}" fetch origin main --quiet 2>/dev/null || true
  git -C "${clone_dir}" fetch origin "refs/tags/${tag}:refs/tags/${tag}" --quiet 2>/dev/null \
    || git -C "${clone_dir}" fetch origin --tags --quiet 2>/dev/null || true
  main_sha="$(git -C "${clone_dir}" rev-parse "origin/main" 2>/dev/null)" || return 0
  release_sha="$(hearth_git_release_commit_sha "${tag}" "${clone_dir}")" || return 0
  printf '%s\n' "==> Release ${tag} → commit ${release_sha:0:12} (GitHub release zip)"
  printf '%s\n' "==> origin/main → ${main_sha:0:12}"
  if [[ "${release_sha}" == "${main_sha}" ]]; then
    return 0
  fi
  local changes
  changes="$(git -C "${clone_dir}" diff --name-only "${release_sha}..${main_sha}" -- HearthApp/ 2>/dev/null || true)"
  if [[ -z "${changes}" ]]; then
    return 0
  fi
  local count
  count="$(printf '%s\n' "${changes}" | sed '/^$/d' | wc -l | tr -d ' ')"
  printf 'warning: ═══════════════════════════════════════════════════════════\n' >&2
  printf 'warning: Hearth.app release %s is BEHIND origin/main for the Mac UI (%s HearthApp/** files).\n' \
    "${tag}" "${count}" >&2
  printf 'warning: install-dev.sh always installs the latest *published* GitHub Release zip,\n' >&2
  printf 'warning: not your local main checkout. Draft/prerelease releases are ignored.\n' >&2
  printf 'warning: Cut a new tag (e.g. hearth-v0.7.6) via workflow_dispatch on macos-app-release.yml.\n' >&2
  printf 'warning: ═══════════════════════════════════════════════════════════\n' >&2
  while IFS= read -r line; do
    [[ -n "${line}" ]] || continue
    printf 'warning:   %s\n' "${line}" >&2
  done <<<"${changes}"
  _HEARTH_RELEASE_STALE=1
}

hearth_write_install_state() {
  if [[ "${HEARTH_INSTALL_MODE:-bundled}" == "bundled" && -n "${BUNDLED_DAEMON_ROOT:-}" ]]; then
    export HEARTH_STATE_REPO="${BUNDLED_DAEMON_ROOT}"
  else
    export HEARTH_STATE_REPO="${CLONE_DIR:-${HOME}/hearth}"
  fi
  export HEARTH_STATE_MODEL="${MODEL:-llama3.2}"
  export HEARTH_STATE_VERSION="${HEARTH_INSTALL_STATE_VERSION}"
  export HEARTH_STATE_TOKEN_PRESENT=0
  export HEARTH_STATE_DAEMON_PLIST=0
  hearth_telegram_token_present && export HEARTH_STATE_TOKEN_PRESENT=1
  [[ -f "${HOME}/Library/LaunchAgents/com.hearth.daemon.plist" ]] && export HEARTH_STATE_DAEMON_PLIST=1
  local dest
  dest="$(hearth_install_state_path)"
  mkdir -p "$(dirname "${dest}")"
  python3 - "${dest}" <<'PY'
import datetime, json, os, sys

dest = sys.argv[1]
payload = {
    "state_version": int(os.environ["HEARTH_STATE_VERSION"]),
    "written_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "repo_path": os.environ["HEARTH_STATE_REPO"],
    "ollama_model": os.environ["HEARTH_STATE_MODEL"],
    "token_present": os.environ.get("HEARTH_STATE_TOKEN_PRESENT") == "1",
    "daemon_launchagent_installed": os.environ.get("HEARTH_STATE_DAEMON_PLIST") == "1",
    "dev_test_install": True,
    "channels": "telegram-only",
}
with open(dest, "w", encoding="utf-8") as f:
    json.dump(payload, f, indent=2)
    f.write("\n")
PY
}
