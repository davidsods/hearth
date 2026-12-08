# Local-only policy (hearth-nb)

Hearth’s nanobot engine is a **local-only Mac assistant**: the default model path is **Ollama on loopback**. Any packet that leaves the machine must be **expected, user-attributed, and auditable**.

This document is the product policy (HEA-242). Enforcement is layered:

1. **In-process** — Python socket guard (`HEARTH_NB_EGRESS_ENFORCE_ENABLED`) plus `HEARTH_EGRESS_LOG` attribution (HEA-158/163/176/161).
2. **OS-level (opt-in)** — `sandbox-exec` Seatbelt profile via `HEARTH_NB_OS_EGRESS_ENFORCE` (this ticket), covering **the whole hearth-nb process tree** including subprocesses and non-Python sockets.

## What may leave the Mac

| Traffic class | Examples | When |
|---------------|----------|------|
| **Loopback inference** | `127.0.0.1:11434` (Ollama) | Every turn while the daemon runs |
| **Messaging channel** | `api.telegram.org` (Telegram Bot API) | Incoming/outgoing messages when Telegram is enabled |
| **User-invoked web tools** | Declared hosts for `search_web`, `research_web_page`, `weather_lookup` (see `hearth_nb.egress_hosts`) | Only inside an open tool span with declared hosts |
| **Model downloads** | Ollama registry / `ollama pull` | **Setup only**, not steady-state daemon traffic |
| **Shortcuts (disclosed)** | Network use inside a user-run Shortcut | Documented in tool help; not an silent allowlist |

Tool traffic must match **declared hosts** (and DNS-pinned IPs at span open). Redirects during `search_web` are recorded and enforced in-process.

## What may not leave the Mac

- **Cloud model providers** (`api.openai.com`, `api.anthropic.com`, OpenRouter, etc.) — inference stays on Ollama.
- **Telemetry or auto-update channels** not named in the policy above.
- **Anything unattributed** — no outbound connect without a tool span, channel span, or loopback Ollama path.
- **Sandbox escapes** — subprocesses and native-code HTTP clients (e.g. search backends using non-Python sockets) must not bypass enforcement when OS egress is enabled.

## OS enforcement options (research)

| Mechanism | Pros | Cons | Root / entitlement |
|-----------|------|------|--------------------|
| **`sandbox-exec` SBPL** (chosen) | Ships on macOS; inherited by child processes; host/IP rules; no install | Deprecated API but still active on Sonoma/Sequoia; static IP allowlist at profile write | **Neither** |
| **Network Extension content filter** | Per-flow policy, host rules | Needs Apple entitlement (`com.apple.developer.networking.networkextension`) | Entitlement |
| **`pf` anchors** | Powerful firewall | Requires root to install rules at runtime | Root |
| **Local allowlisting proxy** | Dynamic per-span rules | Every client must honor `HTTP_PROXY`/`HTTPS_PROXY`; raw TCP tools bypass | Neither (if combined with loopback-only sandbox) |

**Choice:** **`sandbox-exec`** with a generated Seatbelt profile under `HEARTH_DATA_DIR/os-egress.sb`, launched from `scripts/hearth-nb-os-egress-wrap.sh` when `HEARTH_NB_OS_EGRESS_ENFORCE=1`.

- **Default:** off (`HEARTH_NB_OS_EGRESS_ENFORCE` unset or any value other than `1`/`true`/`yes`/`on`).
- **Test bot:** `scripts/com.hearth.nb-test.plist.template` enables the flag and sets `HEARTH_EGRESS_LOG` for attribution.
- Profile allows **loopback** (Ollama) plus **baseline infrastructure IPs** resolved at write time (Telegram API, search backends, Open-Meteo). Novel `research_web_page` hosts rely on in-process enforcement unless their IPs are added to a refreshed profile (follow-up: dynamic proxy).

## Blocked attempts in the egress log

Rows with `"kind": "egress_blocked"` are appended when:

- the in-process guard refuses a connect (`"layer": "enforce"`), or
- an OS egress helper logs a refused probe or failed subprocess check (`"layer": "os"`).

`summarize` prints these as `LOGGED` and **does not** treat them as `EGRESS_FAIL` (they are evidence of enforcement working).

## Operator commands

```bash
# Regenerate profile only (macOS)
python -m hearth_nb.os_egress write-profile ~/.hearth/nb-test/os-egress.sb

# Mac verification against the test daemon (owner machine)
./scripts/verify-os-egress.sh
```

## Related code

- `hearth_nb/os_egress.py` — profile generation and probes
- `hearth_nb/egress_enforce.py` — in-process guard
- `hearth_nb/egress_logger.py` — audit log + `egress_blocked` rows
- `scripts/hearth-nb-os-egress-wrap.sh` — launchd entry wrapper