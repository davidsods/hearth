# Channel hub (M6)

All messaging surfaces normalize through one **channel hub** into the same `ConversationService` → `Agent` → local Ollama.

```
Inbound (TG / iMsg / WA) → ChannelAdapter.handle_inbound()
    → thread_id_for(channel, sender)
    → ConversationService.handle_turn()
    → ChannelAdapter.send_text()
```

## Adapters

| Channel | Module | Inbound | Outbound |
|---------|--------|---------|----------|
| Telegram | `channels/telegram_adapter.py` | Bot API long-poll | `send_message` |
| iMessage | `channels/imessage_adapter.py` | JSONL inbox poll (Mac) | AppleScript → Messages |
| WhatsApp | `channels/whatsapp_adapter.py` | Cloud API webhook (loopback) | Graph API `messages` |

Enable with:

```bash
HEARTH_CHANNEL_TELEGRAM_ENABLED=true   # default true
HEARTH_CHANNEL_IMESSAGE_ENABLED=false
HEARTH_CHANNEL_WHATSAPP_ENABLED=false
```

At least one channel must be enabled to start `hearth-daemon`.

## Thread memory keys

| Channel | SQLite `chat_id` |
|---------|------------------|
| Telegram | `123456789` (unchanged from M1–M5) |
| iMessage | `imessage:+1555…` |
| WhatsApp | `whatsapp:1555…` |

## Further reading

- `docs/imessage.md` — Mac entitlements & bridge scaffold
- `docs/telegram-documents.md` — PDF, text, and Word files sent in Telegram (HEA-73)
- `docs/whatsapp-setup.md` — Meta Business onboarding (David)