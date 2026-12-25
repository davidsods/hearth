"""Open the local, user-controlled Hearth sign-in window."""

from __future__ import annotations

import subprocess
import sys

from hearth_nb.browser.profile import lock_signed_in_profile
from hearth_nb.flags import nb_browser_signed_in_profile_enabled
from hearth_nb.settings import browser_sign_in_environment


def chromium_executable() -> str:
    from playwright.sync_api import sync_playwright

    # Discover the bundled executable and stop the driver before opening the window.
    with sync_playwright() as playwright:
        return playwright.chromium.executable_path


def open_sign_in_window() -> None:
    with lock_signed_in_profile() as profile:
        subprocess.run(
            [chromium_executable(), f"--user-data-dir={profile}", "--profile-directory=Default",
             "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-background-mode",
             "--disable-background-networking", "--disable-component-update", "--disable-session-crashed-bubble",
             "--disable-breakpad", "--disable-extensions", "--disable-logging", "about:blank"],
            env=browser_sign_in_environment(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )


def main() -> int:
    if sys.platform != "darwin" or not nb_browser_signed_in_profile_enabled():
        print("Hearth browser sign-in requires macOS and all three browser flags, including "
              "HEARTH_NB_BROWSER_SIGNED_IN_PROFILE_ENABLED.", file=sys.stderr)
        return 1
    print("Open the site in the Hearth window and sign in there. Quit Chromium with Command-Q when done.", flush=True)
    try:
        open_sign_in_window()
    except BlockingIOError:
        print("The Hearth browser profile is in use. Retry after the other browser task or window closes.", file=sys.stderr)
    except (ImportError, OSError, ValueError, TypeError, AttributeError, subprocess.CalledProcessError):
        print("Could not open the Hearth sign-in window. Check the Hearth data directory and Chromium installation.", file=sys.stderr)
    else:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
