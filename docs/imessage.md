# iMessage channel (M6)

Hearth's iMessage path is **Mac-native** and intentionally scoped: Apple does not offer a supported third-party iMessage Bot API. Production quality depends on macOS permissions, David's Apple Developer program choices, and honest documentation of limits.

## Architecture

| Piece | Role |
|-------|------|
| `IMessageBridge.swift` (HearthApp) | **macOS-only** scaffold that will append inbound messages to a JSONL inbox (future: Messages automation / IMCore — **blocked on Apple entitlements**). |
| `hearth_daemon.channels.imessage_adapter` | Polls `HEARTH_IMESSAGE_INBOX_PATH`, routes through the same `ConversationService` as Telegram/WhatsApp. |
| `imessage_macos.send_imessage_applescript` | Outbound replies via Messages.app AppleScript (**Automation** permission). |

Inbound thread ids are stored as `imessage:<handle>` in SQLite (Telegram keeps bare numeric ids for backward compatibility).

## Configuration

```bash
HEARTH_CHANNEL_IMESSAGE_ENABLED=true
HEARTH_IMESSAGE_INBOX_PATH=data/imessage-inbox.jsonl
HEARTH_IMESSAGE_ALLOWED_HANDLES=+15551234567,you@icloud.com
# Local dogfooding only:
# HEARTH_IMESSAGE_ALLOW_UNRESTRICTED=true
HEARTH_IMESSAGE_POLL_SECONDS=2
```

## macOS permissions & entitlements

Hearth.app onboarding includes a guided step that deep-links to **Privacy_AllFiles** (chat.db / Full Disk Access) and **Privacy_Automation** (Messages), verifies both checks, and allows **Skip iMessage for now**.

| Requirement | Notes |
|-------------|-------|
| **Full Disk Access** | Required to read `~/Library/Messages/chat.db` for inbound message detection. |
| **Automation → Messages.app** | Required for AppleScript send path. User grants in System Settings → Privacy & Security. |
| **App Store / notarization** | No public iMessage entitlement for arbitrary assistants. Hearth stays **dev-signed / private distribution** until Apple policy is clear. |
| **Private APIs (IMCore)** | Faster inbound detection but **high review / ToS risk** — deferred; bridge file is the supported scaffold. |

## Building the Mac bridge

`HearthApp/IMessageBridge.swift` compiles only on macOS (`#if os(macOS)`). On Linux CI it is excluded from the Xcode target graph via conditional compilation in source — **Swift compile still happens on Mac builders only** (see `HearthApp/README.md`).

David must decide before production:

1. Whether to pursue AppleScript-only (simpler, user-visible Automation prompts).
2. Whether to invest in a privileged helper / IMCore path (engineering + legal review).

## Inbox JSONL format

One JSON object per line:

```json
{"sender_id": "+15551234567", "text": "Hello Hearth", "display_name": "David"}
```

The daemon reads new lines on each poll; the app bridge is responsible for deduplication upstream.