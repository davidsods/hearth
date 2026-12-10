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
| Accessibility | `kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly` |
| iCloud sync | `kSecAttrSynchronizable` = false |
| Mechanism | `SecAccessControlCreateWithFlags` with **no** `kSecAccessControlPrivateKeyUsage` / device-passcode flags, attached as `kSecAttrAccessControl` on add |

macOS attaches the **code identity of the process that called `SecItemAdd`** to the item’s trusted-application ACL. That is **not** the same as locking to `Hearth.app` when hearth-nb runs as a non-sandboxed Python interpreter:

- **Dev / LaunchAgent:** trusted identity is the **venv Python binary** (e.g. `…/venv-nb/bin/python3`) that stored the secret. `com.hearth.nb` must run the **same** interpreter path for silent reads.
- **Reads** use `kSecUseAuthenticationUIFail` so launchd does not hang on a Keychain prompt.
- **Other apps** (including another Python build or venv) do not get the legacy `-A` “any app” behavior; they should prompt or fail.
- **Follow-up:** a signed app helper or `keychain-access-groups` in `Hearth.app` can narrow trust further; not in this PR.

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