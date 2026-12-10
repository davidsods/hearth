# hearth-nb Keychain backend (HEA-258)

Safety prerequisite for Google read-only connect: store OAuth material in the macOS login keychain without the `security` CLI (no secrets in argv) and without `add-generic-password -A` (which allows any application to read the item).

Implementation: `hearth_nb.keychain` — PyObjC **Security.framework** (`SecItemAdd` / `SecItemCopyMatching` / `SecItemUpdate` / `SecItemDelete`). Dependency: **pyobjc-framework-Security** 13.1 (MIT), wired through the `hearth-nb[macos]` extra.

## Service namespace

| Service constant | String | Use (HEA-258) |
|------------------|--------|----------------|
| `GOOGLE_OAUTH_SERVICE` | `hearth-google-oauth` | Refresh tokens, access tokens |
| `GOOGLE_CLIENT_SERVICE` | `hearth-google-client` | OAuth client id/secret |

Only these service names are accepted by the API allowlist.

## Access control

| Setting | Value |
|---------|--------|
| Accessibility | `kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly` on add |
| iCloud sync | `kSecAttrSynchronizable` = false |
| App restriction | `SecAccessCreate(descriptor, trustedList, &access)` — CFString label `hearth:<service>`, trusted list = **one** `SecTrustedApplicationCreateFromPath` entry; `kSecAttrAccess` on the item |

The trusted path defaults to `os.path.realpath(sys.executable)`. Callers may pass a different path to `SecurityFrameworkBackend(trusted_executable_path=…)` (e.g. the `Hearth.app` helper binary once Google connect wires it). There is no `-A`-style “any application” ACL. If trusted-app or `SecAccessCreate` fails, `set` raises `KeychainError` and **does not** call `SecItemAdd`.

- **LaunchAgent:** use the same interpreter (or app binary) path at store and read time.
- **Reads** use `kSecUseAuthenticationUIFail` so launchd does not hang on a Keychain prompt.
- **Live keychain tests** are opt-in: `HEARTH_KEYCHAIN_LIVE=1` (see `hearth-nb/tests/test_hearth_nb_keychain_live.py` and `scripts/hearth-nb-keychain-live-probe.sh`); CI uses the in-memory backend and fake Security tests only.
- **Google OAuth callers** use `hearth_nb.google_oauth_keychain` (keychain only; no `.env` or file overrides). Telegram and Tavily are unchanged.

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

## Manual LaunchAgent read check (macOS)

Use **synthetic** values only; do not read or print production `com.hearth.*`, Telegram, or Tavily items.

1. Install macOS deps: `pip install -e "hearth-nb[macos]"` (same venv `com.hearth.nb` uses).
2. Store a probe (replace account suffix):

   ```bash
   NB_PY=~/path/to/venv-nb/bin/python
   "$NB_PY" -c '
   from hearth_nb.keychain import GOOGLE_OAUTH_SERVICE, set_secret
   set_secret(GOOGLE_OAUTH_SERVICE, "launchd-probe-synthetic", "probe-not-a-real-token")
   '
   ```

3. Read with the **same** `$NB_PY` (simulates LaunchAgent):

   ```bash
   "$NB_PY" -c '
   from hearth_nb.keychain import GOOGLE_OAUTH_SERVICE, get_secret
   v = get_secret(GOOGLE_OAUTH_SERVICE, "launchd-probe-synthetic")
   assert v == "probe-not-a-real-token", "unexpected"
   print("launchd-style read OK (value not printed)")
   '
   ```

4. Delete the probe:

   ```bash
   "$NB_PY" -c '
   from hearth_nb.keychain import GOOGLE_OAUTH_SERVICE, delete_secret
   delete_secret(GOOGLE_OAUTH_SERVICE, "launchd-probe-synthetic")
   '
   ```

5. Optional: after `bash scripts/hearth-sync-nb-launch-agent.sh`, run step 3 again from the plist’s `ProgramArguments` python path without Keychain UI.

## Follow-ups (out of scope for HEA-258 prerequisite B)

These paths still use the `security` CLI or env/file fallbacks; migrate in separate tickets:

| Area | Module | Today |
|------|--------|--------|
| Tavily API key | `hearth_nb.tavily_search` | `security find-generic-password` + `HEARTH_TAVILY_API_KEY` override |
| Test bot token | `hearth_nb.test_bot_token` | `security` + vault + `.env` |
| Telethon round trip (dev) | `hearth_nb_dev.telegram_roundtrip` | `security add-generic-password -A` |

Do not reuse those helpers for Google OAuth; use `hearth_nb.keychain` only.