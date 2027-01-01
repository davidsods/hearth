"""Read the frontmost macOS app and its focused window for direct display."""

from __future__ import annotations

import json
import re
import subprocess

_REQUEST = re.compile(
    r"(?:what(?: is|'s) (?:the )?(?:frontmost|active|focused) (?:mac )?(?:app|application)"
    r"|which (?:mac )?(?:app|application) is (?:frontmost|active|focused)"
    r"|(?:show me|inspect|identify) the (?:frontmost|active|focused) (?:mac )?(?:app|application))"
    r"(?: and (?:the |its )?focused window(?: title)?)?[?.!]?",
    re.IGNORECASE,
)
_PERMISSION = (
    "Hearth needs Accessibility permission to inspect the active app. "
    "Go to System Settings → Privacy & Security → Accessibility."
)
_UNAVAILABLE = "I couldn't read the active Mac app."

# JXA bridges the same native APIs as the repo's Swift AX scripts. AXIsProcessTrusted
# checks the grant without prompting. Both attributes are read from the captured app.
_INSPECT = """
ObjC.import("AppKit");
ObjC.import("ApplicationServices");

function run() {
    const denied = {permission_denied: true};
    if (!$.AXIsProcessTrusted()) return JSON.stringify(denied);
    const app = $.NSWorkspace.sharedWorkspace.frontmostApplication;
    const name = ObjC.unwrap(app.localizedName);
    if (!name) return "{}";

    const element = $.AXUIElementCreateApplication(app.processIdentifier);
    $.AXUIElementSetMessagingTimeout(element, 0.5);
    const window = Ref();
    const status = $.AXUIElementCopyAttributeValue(element, $("AXFocusedWindow"), window);
    if (status === Number($.kAXErrorAPIDisabled)) return JSON.stringify(denied);
    if (status === Number($.kAXErrorNoValue) || (status === 0 && !window[0])) {
        return JSON.stringify({app: name, has_window: false});
    }
    if (status !== 0) return JSON.stringify({app: name});

    const title = Ref();
    const titleStatus = $.AXUIElementCopyAttributeValue(window[0], $("AXTitle"), title);
    if (titleStatus === Number($.kAXErrorAPIDisabled)) return JSON.stringify(denied);
    return JSON.stringify({
        app: name,
        has_window: true,
        window: titleStatus === 0 ? ObjC.unwrap(title[0]) : null,
    });
}
"""


def is_mac_app_inspection(text: str) -> bool:
    return _REQUEST.fullmatch(" ".join(text.split())) is not None


def read_frontmost_app() -> dict[str, object]:
    """Read native metadata without activating an app or starting a permission flow."""
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", _INSPECT],
            capture_output=True,
            text=True,
            timeout=3,
            check=True,
        )
        observation = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    return observation if isinstance(observation, dict) else {}


def _display_value(value: str) -> str:
    """Render opaque single-line text, including Markdown characters, literally."""
    line = " ".join(value.split())
    longest = max((len(run) for run in re.findall(r"`+", line)), default=0)
    fence = "`" * (longest + 1)
    return f"{fence} {line} {fence}"


def frontmost_app_reply() -> str:
    observation = read_frontmost_app()
    if observation.get("permission_denied") is True:
        return _PERMISSION
    app = observation.get("app")
    if not isinstance(app, str) or not app.strip():
        return _UNAVAILABLE
    title = observation.get("window")
    if observation.get("has_window") is False:
        window_reply = "No focused window."
    elif isinstance(title, str) and title.strip():
        window_reply = f"Focused window: {_display_value(title)}"
    elif observation.get("has_window") is True:
        window_reply = "The focused window title is unavailable."
    else:
        window_reply = "I couldn't determine the focused window."
    return f"Frontmost app: {_display_value(app)}\n\n{window_reply}"
