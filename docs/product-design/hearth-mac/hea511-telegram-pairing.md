# HEA-511 Telegram pairing

The default-off Mac preview and Telegram adapter use `HEARTH_NB_TELEGRAM_PAIRING=1`. The adapter publishes the initialized bot identity after registering pairing handlers. A five-minute request binds a one-use private-chat confirmation to the selected account and bot. The Mac requires separate approval. The adapter checks the current approval and receipt at ingress, queued delivery, and outbound send. Disconnect removes both files. The eval uses synthetic updates and a mocked Bot API.
