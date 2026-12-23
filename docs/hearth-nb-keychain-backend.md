# hearth-nb Keychain backend (HEA-258)

Safety prerequisite for Google read-only connect: store OAuth material in the macOS login keychain without the `security` CLI (no secrets in argv) and without `add-generic-password -A` (which allows any application to read the item).

Implementation: `hearth_nb.keychain` — PyObjC **Security.framework** (`SecItemAdd` / `SecItemCopyMatching` / `SecItemUpdate` / `SecItemDelete`). Dependency: **pyobjc-framework-Security** 13.1 (MIT), wired through the `hearth-nb[macos]` extra.

## Service namespace

| Service constant | String | Use (HEA-258) |
|------------------|--------|----------------|
| `GOOGLE_OAUTH_SERVICE` | `hearth-google-oauth` | Refresh tokens, access tokens |
| `GOOGLE_CLIENT_SERVICE` | `hearth-google-client` | OAuth client id/secret |

The login-Keychain API accepts these two service names. DP mode uses the services in `HEARTH_KEYCHAIN_ITEMS` and restricts writes to the registered service and account pairs.

## Login-Keychain access control

| Setting | Value |
|---------|--------|
| Accessibility | `kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly` on add |
| iCloud sync | `kSecAttrSynchronizable` = false |
| App restriction | `SecAccessCreate(descriptor, trustedList, &access)` — CFString label `hearth:<service>`, trusted list = **one** `SecTrustedApplicationCreateFromPath` entry; `kSecAttrAccess` on the item |

The trusted path defaults to `os.path.realpath(sys.executable)`. Callers may pass a different path to `SecurityFrameworkBackend(trusted_executable_path=…)` (e.g. the `Hearth.app` helper binary once Google connect wires it). There is no `-A`-style “any application” ACL. If trusted-app or `SecAccessCreate` fails, `set` raises `KeychainError` and **does not** call `SecItemAdd`.

- **LaunchAgent:** use the same interpreter (or app binary) path at store and read time.
- **Reads** use `kSecUseAuthenticationUIFail` so launchd does not hang on a Keychain prompt.
- **Live login-Keychain tests** are opt-in via `HEARTH_KEYCHAIN_LIVE=1 bash scripts/hearth-nb-keychain-live-probe.sh`. The launcher puts `HEARTH_DATA_DIR` in a fresh temporary directory and uses a unique `synthetic-hea260-<uuid>` account. On normal exit, Ctrl-C or SIGTERM it stops pytest before deleting the account and removing the temporary directory.
- **Google OAuth callers** use `hearth_nb.google_oauth_keychain` (Keychain only). `HEARTH_NB_KEYCHAIN_DATA_PROTECTION` defaults to off.

## CI and signed Mac verification

Bundled CI imports `hearth_nb.keychain`, validates the login service allowlist and the DP item registry, and round-trips a synthetic secret in `MemoryKeychainBackend`. The real macOS build also imports PyObjC Security.framework from the ad-hoc-signed bundle. With `HEARTH_NB_KEYCHAIN_DATA_PROTECTION=1`, the host must raise `-34018` for missing entitlements. The fixture rejects Keychain item calls and checks that the DP read raises even with a synthetic `.env` fallback loaded.

Successful DP operations require a real Apple-signed `HearthNBHost` with a `keychain-access-groups` entitlement and a matching provisioning profile. On a signed Mac test installation, verify that real DP `SecItem*` operations succeed with a synthetic item, the LaunchAgent reads the item in the background after reboot and first unlock, and `--remove-everything` wipes live Hearth DP Keychain items. Use a disposable test installation for the uninstall check.

## API (never logs values)

```python
from hearth_nb.keychain import (
    GOOGLE_OAUTH_SERVICE,
    delete_secret,
    get_secret,
    set_secret,
)

set_secret(GOOGLE_OAUTH_SERVICE, "refresh", "<synthetic-only-in-tests>")
token = get_secret(GOOGLE_OAUTH_SERVICE, "refresh")
delete_secret(GOOGLE_OAUTH_SERVICE, "refresh")
```

`KeychainError` includes operation, service, account, and OSStatus only — never secret bytes.

Tests use `memory_keychain_backend()` via `set_backend_for_tests()` (pytest only).

## Run the isolated login-Keychain probe (macOS)

Install `hearth-nb[dev,macos]` in the Python environment used for the probe. Set `HEARTH_NB_PYTHON` to select the interpreter for both operations.

```bash
HEARTH_NB_PYTHON=/path/to/venv-nb/bin/python HEARTH_KEYCHAIN_LIVE=1 \
  bash scripts/hearth-nb-keychain-live-probe.sh
```

The probe uses synthetic values and a temporary data directory. It rejects a `TMPDIR` inside a production Hearth data directory, including the directory saved in the `com.hearth.nb` LaunchAgent plist. The launcher reads the plist without modifying it and stops if an existing plist cannot be read safely. If the launcher itself receives `SIGKILL`, any residual files are isolated from the LaunchAgent data directory.

## Follow-ups (out of scope for HEA-258 prerequisite B)

These paths still use the `security` CLI or env/file fallbacks; migrate in separate tickets:

| Area | Module | Today |
|------|--------|--------|
| Tavily API key | `hearth_nb.tavily_search` | `security find-generic-password` + `HEARTH_TAVILY_API_KEY` override |
| Test bot token | `hearth_nb.test_bot_token` | `security` + vault + `.env` |
| Telethon round trip (dev) | `hearth_nb_dev.telegram_roundtrip` | `security add-generic-password -A` |

Do not reuse those helpers for Google OAuth; use `hearth_nb.keychain` only.
