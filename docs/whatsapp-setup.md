# WhatsApp setup guide (for David)

This guide walks through connecting Hearth on your **home Mac mini** to the official **WhatsApp Business Cloud API**. You do the Meta account steps; Hearth handles the code once your `.env` is filled in.

**Plain language summary:** Meta hosts the WhatsApp “phone line” in the cloud. When someone texts that number, Meta sends an event to a **webhook URL** on the public internet. A small **tunnel** on your Mac forwards that traffic to Hearth, which listens only on `127.0.0.1` (your machine, not the open internet).

---

## What you will need

| Item | Who pays | Typical cost |
|------|----------|--------------|
| [Meta Business portfolio](https://business.facebook.com/) | Free to create | **$0** |
| Meta Developer app + WhatsApp product | Free | **$0** |
| **Test number** (Meta gives one in dev mode) | Meta | **$0** for development |
| **Dedicated business number** (real SMS/voice line) | You / carrier or Meta | **~$0–15/mo** (varies by country) |
| WhatsApp **conversation** charges | Meta per [pricing](https://developers.facebook.com/docs/whatsapp/pricing) | **Free tier** for many service convos; marketing/templates billed per message |
| **Tunnel** (Cloudflare Tunnel or ngrok) | See below | **$0** on free tiers we recommend |

Hearth does **not** include a tunnel—you run one on the Mac mini so Meta can reach the local webhook port.

---

## Step 1 — Meta Business account

1. Go to [business.facebook.com](https://business.facebook.com/) and create a **Business portfolio** (use your real business or personal brand name).
2. Complete any **business verification** Meta requests if you later move to production scale; dev/testing often works before full verification.

---

## Step 2 — Developer app and WhatsApp product

1. Open [developers.facebook.com](https://developers.facebook.com/).
2. **Create app** → type **Business** (or “Other” if the UI differs).
3. Add product **WhatsApp** → **Set up**.
4. On **WhatsApp → API setup**, note:
   - **Phone number ID** (not the phone digits—a long numeric ID).
   - **WhatsApp Business Account ID** (for dashboard navigation).
5. Under **App settings → Basic**, copy:
   - **App ID**
   - **App secret** (click Show) → this becomes `HEARTH_WHATSAPP_APP_SECRET`.

---

## Step 3 — Test number vs your own number

| Mode | Best for | Notes |
|------|----------|------|
| **Meta test number** | First messages, proving Hearth works | Shown in API setup; limited recipients (add test numbers in dashboard). |
| **Dedicated real number** | Dogfooding on your actual WhatsApp line | Add via WhatsApp Manager; may need business verification for some regions. |

Start with the **test number**. Switch to a dedicated number when you are ready for daily use.

---

## Step 4 — Permanent access token (system user)

Short-lived tokens from the API setup page expire. For a Mac mini that runs 24/7, use a **System User** token:

1. **Business settings** → **Users → System users** → Add.
2. Assign assets: your **app** and **WhatsApp account**, with **whatsapp_business_messaging** (and management if offered).
3. **Generate token** → select your app → copy the token → `HEARTH_WHATSAPP_ACCESS_TOKEN`.

Store it only in `.env` or Application Support config—never commit or paste into chat.

---

## Step 5 — Verify token (you invent this)

Pick any long random string (e.g. a password generator). You will enter the **same** value in two places:

- Hearth: `HEARTH_WHATSAPP_VERIFY_TOKEN`
- Meta: **WhatsApp → Configuration → Webhook → Verify token**

Meta uses it once during webhook setup (GET challenge).

---

## Step 6 — Webhook URL and the home Mac mini

Hearth listens on loopback only:

```text
http://127.0.0.1:8765/webhook
```

Meta requires **HTTPS** on a **public hostname**. Your Mac is at home behind a router, so you need a tunnel.

### Recommended free tunnels (pick one)

| Option | Free tier | Pros | Cons |
|--------|-----------|------|------|
| **[Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/)** (`cloudflared`) | Yes, no time limit | Stable URL with your domain; no random URL churn | Needs a domain on Cloudflare (free DNS works) |
| **[ngrok](https://ngrok.com/)** free | Yes | Fastest first test; one command | Free URLs change on restart unless paid |
| **Tailscale Funnel** | Limited free | Good if you already use Tailscale | Extra setup; not covered step-by-step here |

**Suggestion:** use **Cloudflare Tunnel** for something you leave running on the Mac mini; use **ngrok** for a 10-minute sanity check.

Example (ngrok)—after installing ngrok and authenticating:

```bash
ngrok http 8765
```

Copy the `https://….ngrok-free.app` URL. In Meta → WhatsApp → Configuration → Webhook:

- **Callback URL:** `https://YOUR-TUNNEL-HOST/webhook` (must match `HEARTH_WHATSAPP_WEBHOOK_PATH`, default `/webhook`)
- **Verify token:** same as `HEARTH_WHATSAPP_VERIFY_TOKEN`
- Subscribe to field **messages**

Click **Verify and save**. Hearth must be running with the webhook enabled when you verify.

### Cloudflare Tunnel (sketch)

1. Install `cloudflared` on the Mac mini.
2. Create a tunnel in the Cloudflare Zero Trust dashboard pointing to `http://127.0.0.1:8765`.
3. Attach a hostname like `hearth-wa.yourdomain.com` → use `https://hearth-wa.yourdomain.com/webhook` in Meta.

Keep the tunnel process running under `launchd` or your process manager alongside Hearth.

---

## Step 7 — Hearth environment variables

In `.env` or Application Support settings:

```bash
HEARTH_CHANNEL_WHATSAPP_ENABLED=true

HEARTH_WHATSAPP_ACCESS_TOKEN=         # System user token
HEARTH_WHATSAPP_PHONE_NUMBER_ID=       # From API setup
HEARTH_WHATSAPP_VERIFY_TOKEN=         # Your invented verify string
HEARTH_WHATSAPP_APP_SECRET=           # App settings → Basic

# Who may chat (WhatsApp ids are usually digits, no +)
HEARTH_WHATSAPP_ALLOWED_SENDERS=15551234567
# Local dogfooding only — not for production:
# HEARTH_WHATSAPP_ALLOW_UNRESTRICTED=true

HEARTH_WHATSAPP_WEBHOOK_ENABLED=true
HEARTH_WHATSAPP_WEBHOOK_HOST=127.0.0.1
HEARTH_WHATSAPP_WEBHOOK_PORT=8765
HEARTH_WHATSAPP_WEBHOOK_PATH=/webhook
```

Restart the daemon. Run:

```bash
hearth-daemon --doctor
```

Fix any red WhatsApp lines before testing.

---

## Security (what Hearth enforces)

- **Allowlist:** unknown senders get a short “not enabled” reply; configure `HEARTH_WHATSAPP_ALLOWED_SENDERS`.
- **Webhook verify (GET):** Meta’s challenge only succeeds when the verify token matches.
- **Webhook signatures (POST):** Hearth checks `X-Hub-Signature-256` using `HEARTH_WHATSAPP_APP_SECRET`.
- **Loopback bind:** default host is `127.0.0.1`; only the tunnel should expose the port.

---

## Troubleshooting

| Symptom | What to check |
|---------|----------------|
| Webhook verify fails in Meta | Daemon running; tunnel points to `8765`; verify token matches exactly |
| No inbound messages | Tunnel still running; webhook subscribed to **messages**; correct phone number ID |
| Sends fail with token message | Regenerate system user token; update `HEARTH_WHATSAPP_ACCESS_TOKEN` |
| `Invalid signature` in logs | `HEARTH_WHATSAPP_APP_SECRET` must match the app that owns the webhook |
| Unauthorized sender | Add their WhatsApp id (from webhook logs) to `HEARTH_WHATSAPP_ALLOWED_SENDERS` |

---

## Local development without Meta

CI and unit tests mock the Graph API and webhook. To simulate inbound messages in code, use `WhatsAppAdapter.inject_inbound()` (see `tests/test_channels.py`).

For a real device test, complete the Meta steps above with a **test number** first.