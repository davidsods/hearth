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
- **Local forwarders** — the OS profile allows **only the configured Ollama TCP port** on `127.0.0.1` / `::1`, not a blanket loopback allow that could reach a local proxy.

## Residual risks (OS + in-process)

| Risk | Mitigation today | Gap |
|------|------------------|-----|
| **Raw TCP to arbitrary remote hosts** | Default SBPL allows **only** `localhost:<Ollama>` and `localhost:<egress-proxy>`; a **localhost CONNECT proxy** (sibling of the sandboxed daemon) enforces baseline + dynamic tool hosts | Clients that ignore `HTTP_PROXY`/`HTTPS_PROXY` and open direct remote sockets are blocked at the OS layer |
| **DNS rebinding** | In-process enforcement matches **declared hostnames** and pinned IPs at span open | OS layer cannot express per-host rules; rebinding is partly covered in-process, not at the kernel for every client |
| **Stale policy** | Profile is rewritten at daemon start (wrapper) | Port rules rarely change; host additions are enforced in-process without SBPL edits |
| **HTTP(S) proxies in the environment** | `hearth-nb-os-egress-wrap.sh` strips operator proxies, starts the hearth proxy, then sets `HTTP_PROXY`/`HTTPS_PROXY` to loopback only | Misconfigured clients with `trust_env` off bypass the proxy (still blocked for non-loopback by SBPL) |

## OS enforcement options (research)

| Mechanism | Pros | Cons | Root / entitlement |
|-----------|------|------|--------------------|
| **`sandbox-exec` SBPL** (chosen) | Ships on macOS; inherited by child processes; port rules macOS accepts (`localhost:N`, `*:N`); no install | Deprecated API but still active on Sonoma/Sequoia; **no per-host OS allowlist** (Seatbelt rejects non-loopback IPs) | **Neither** |
| **Network Extension content filter** | Per-flow policy, host rules | Needs Apple entitlement (`com.apple.developer.networking.networkextension`) | Entitlement |
| **`pf` anchors** | Powerful firewall | Requires root to install rules at runtime | Root |
| **Local allowlisting proxy** | Dynamic per-span rules; works with loopback-only SBPL | Every HTTPS client must use the proxy; raw TCP to remote IPs is denied by Seatbelt | Neither |

**Choice:** **`sandbox-exec`** with a generated Seatbelt profile under `HEARTH_DATA_DIR/os-egress.sb`, launched from `scripts/hearth-nb-os-egress-wrap.sh` when `HEARTH_NB_OS_EGRESS_ENFORCE=1`.

- **Default:** off (`HEARTH_NB_OS_EGRESS_ENFORCE` unset or any value other than `1`/`true`/`yes`/`on`). When off, the wrapper removes `os-egress.sb` from `HEARTH_DATA_DIR` if present.
- **Test bot:** `scripts/com.hearth.nb-test.plist.template` enables the flag and sets `HEARTH_EGRESS_LOG` for attribution.
- **OS layer + localhost CONNECT proxy:** deny-by-default with **only** `localhost:<Ollama port>`, `localhost:<egress-proxy port>`, and the **mDNSResponder** Unix socket for DNS. There is **no** `*:443` / `*:80` wildcard escape hatch.
- The wrapper starts **`python -m hearth_nb.egress_proxy serve`** on `HEARTH_NB_EGRESS_PROXY_PORT` (default `18443`) **outside** `sandbox-exec`, with feature flags in the **proxy process environment** (same vars as production, set by the wrapper — not by the sandboxed daemon). The SBPL profile **denies** the permit socket path; the launcher handoff-authenticates an **inherited fd** (`HEARTH_NB_EGRESS_PERMIT_FD`) before `sandbox-exec`. The handoff token is **not** passed into the sandboxed process environment. Span **open** IPC is attribution bookkeeping; **redirect** IPC registers dynamic CONNECT hosts when combined with proxy-side flags.
- **CONNECT authorization** is static: baseline infrastructure hosts (respecting `HEARTH_WEB_RESEARCH_ENABLED`, `HEARTH_NB_TAVILY_ENABLED`, etc.) plus, when those flags are on, **redirect-registered** hosts for an active **`research_web_page`** or **`browser_*`** span (via the in-process `note_tool_redirect` → proxy `redirect` IPC). Span **open** IPC lists declared hosts for attribution only and does not authorize CONNECT. Unknown hosts are denied regardless of open-IPC payloads. After `200 Connection Established`, the proxy requires the TLS **SNI** (or HTTP **Host** on port 80) to match the authorized CONNECT hostname so virtual-host / domain-fronting bypasses are rejected. Baseline CONNECTs without an active span are logged as **`attribution: unattributed`**. Upstream connects use **DNS pinning** (resolve once, refuse private/loopback/metadata targets, no raw IP literals).
- **In-process** guard (`HEARTH_NB_EGRESS_ENFORCE_ENABLED` / tool spans) remains authoritative for Python socket hooks and audit attribution.
- Profile write still **resolves** baseline hosts (Telegram API, search backends, Open-Meteo) for validation: **fails** if `api.telegram.org` does not resolve; other empty hosts log a warning. Resolution does **not** emit per-IP SBPL rows.
- **Process marker:** the wrapper sets `HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE=1`. `python -m hearth_nb` refuses to start on macOS when OS enforce is on without this marker.
- Novel `research_web_page` / `browser_*` hosts are authorized at the CONNECT proxy during the tool span (declared hosts primed at span open; further hops via redirect IPC and in-process `note_tool_redirect`).

## Blocked attempts in the egress log

Rows with `"kind": "egress_blocked"` are appended when:

- the in-process guard refuses a connect (`"layer": "enforce"`), or
- an OS egress helper logs a refused probe or failed subprocess check (`"layer": "os"`).

`summarize` prints these as `LOGGED` and **does not** treat them as `EGRESS_FAIL` (they are evidence of enforcement working).

## Operator runbook

```bash
# Regenerate profile (after DNS/IP changes for baseline hosts or Ollama port change)
export HEARTH_DATA_DIR=~/.hearth/nb-test   # or your data dir
python -m hearth_nb.os_egress write-profile "${HEARTH_DATA_DIR}/os-egress.sb"

# Reload test daemon after profile refresh
launchctl kickstart -k "gui/$(id -u)/com.hearth.nb-test"

# Mac verification against the test daemon (owner machine)
./scripts/verify-os-egress.sh
```

Disable OS egress: unset `HEARTH_NB_OS_EGRESS_ENFORCE` (or set to `0`) and reload the LaunchAgent; the wrapper deletes `os-egress.sb` on the next start path that bypasses enforcement.

## Related code

- `hearth_nb/os_egress.py` — profile generation and probes
- `hearth_nb/egress_proxy.py` — localhost CONNECT proxy (outside Seatbelt)
- `hearth_nb/egress_enforce.py` — in-process guard
- `hearth_nb/egress_logger.py` — audit log + `egress_blocked` rows
- `scripts/hearth-nb-os-egress-wrap.sh` — launchd entry wrapper