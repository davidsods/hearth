# Sign in to sites for Hearth

On macOS, use Hearth’s dedicated Chromium window to sign in to a site you want Hearth to use. In the Hearth Terminal environment, run `python -m hearth_nb.browser.sign_in`. Use the same `HEARTH_DATA_DIR` and browser flag settings as the daemon. The signed-in profile is off by default. For a standard app installation with all three browser flags enabled in the daemon, run the following command.

```sh
hearth_support="$HOME/Library/Application Support/Hearth"
HEARTH_DATA_DIR="$hearth_support/data" \
HEARTH_NB_BROWSER_ENABLED=1 HEARTH_NB_BROWSER_ACTIONS_ENABLED=1 \
HEARTH_NB_BROWSER_SIGNED_IN_PROFILE_ENABLED=1 \
  "$hearth_support/venv-nb/bin/python" -m hearth_nb.browser.sign_in
```

Enter the site address, password, and any verification code in the window. Quit Chromium with **Command-Q** when you finish, then ask Hearth to open the site again. Sites can expire or revoke sessions. If a site uses cookies that expire when the browser closes, you may need to sign in again.

## Architecture review for HEA-292

- The macOS sign-in command launches the Chromium bundled with Playwright 1.49.1 (Apache-2.0). It opens a blank window without a debugging connection. Both launch paths use the macOS Keychain to protect persisted cookies. Password saving and sync are disabled, and Hearth clears pinned tabs and disables session restore before either launch.
- Both launch paths lock `$HEARTH_DATA_DIR/.hearth-browser-profile`. Hearth opens the path without following symlinks and enforces mode `0700`. Playwright uses Chromium’s profile directly and the model receives sanitized page output. Hearth’s file tools refuse the profile directory, and browser request logs contain hostnames only.
- The daemon closes each browsing context and releases the lock while Chromium keeps persistent site state on disk. Browser tasks use the existing scoped request policy, inert pages, secret handoff, and default-off flags. The local sign-in window supports the site’s own scripts and redirects during sign-in.
- Review the shared profile, launcher, Chromium settings, and daemon sandbox before merge. Verify with the synthetic loopback test on macOS using `HEARTH_REQUIRE_CHROMIUM=1`. Capture the smoke result in the ticket before rollout.
