# WhatsApp Business Cloud API (M6)

Hearth uses the **official WhatsApp Business Cloud API** (Graph API). Personal WhatsApp without a business portfolio is **not** supported in this milestone.

## What David must set up (production)

These steps require **David's Meta Business credentials** — the Cloud Agent cannot complete them:

1. Create a [Meta Business portfolio](https://business.facebook.com/) and verify the business (if required for production).
2. In [Meta for Developers](https://developers.facebook.com/), create an app → add **WhatsApp** product.
3. Add a phone number (Business Platform) and note the **Phone Number ID**.
4. Generate a **permanent access token** (System User recommended) with `whatsapp_business_messaging`.
5. Choose a **Verify Token** string (any secret you define) for webhook subscription.
6. Configure the webhook URL to reach the Mac:
   - Hearth binds **loopback only** by default: `http://127.0.0.1:8765/webhook`
   - Expose via reverse proxy / tunnel (Cloudflare Tunnel, ngrok, etc.) — **David runs this**; MVP does not ship a tunnel.

Paid Meta conversation charges apply per WhatsApp pricing; budget accordingly.

## Daemon configuration

```bash
HEARTH_CHANNEL_WHATSAPP_ENABLED=true
HEARTH_WHATSAPP_ACCESS_TOKEN=   # from Meta dashboard
HEARTH_WHATSAPP_PHONE_NUMBER_ID=
HEARTH_WHATSAPP_VERIFY_TOKEN=   # your chosen verify secret
HEARTH_WHATSAPP_ALLOWED_SENDERS=15551234567
# Dogfooding only:
# HEARTH_WHATSAPP_ALLOW_UNRESTRICTED=true

HEARTH_WHATSAPP_WEBHOOK_ENABLED=true
HEARTH_WHATSAPP_WEBHOOK_HOST=127.0.0.1
HEARTH_WHATSAPP_WEBHOOK_PORT=8765
HEARTH_WHATSAPP_WEBHOOK_PATH=/webhook
```

## Webhook vs polling

| Pattern | Hearth behavior |
|---------|-----------------|
| **Webhook (primary)** | Meta POSTs message events to loopback server; daemon parses Cloud API payload. |
| **Polling** | Not supported by Meta — Telegram long-poll pattern does not apply. Tests use `inject_inbound()` mocks. |

## Security posture

- Deny-by-default sender allowlist (`HEARTH_WHATSAPP_ALLOWED_SENDERS`).
- Webhook binds to `127.0.0.1` unless you explicitly change `HEARTH_WHATSAPP_WEBHOOK_HOST` (not recommended on LAN without firewall).
- Outbound sends require approval gate for high-impact **tools**, not for normal assistant replies.

## Local testing without Meta

```python
# pytest covers parse + webhook verify + mocked Graph send — see tests/test_channels.py
```

For integration tests, use Meta's **test phone numbers** in a dev app after David completes developer setup.