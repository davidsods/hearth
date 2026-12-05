"""Hearth Telegram slash-command replies (match ``hearth_daemon`` turn wording)."""

from __future__ import annotations

PRODUCT_NAME = "Hearth"


def build_telegram_start_reply(*, first_name: str | None = None) -> str:
    """``/start`` welcome — same tone as capabilities help; no model call."""
    name = (first_name or "").strip() or "there"
    return (
        f"Hi {name}! I'm {PRODUCT_NAME}, your private assistant on this Mac.\n\n"
        "Send me a message and I'll respond using local Ollama.\n"
        "Type /help to see what I can do."
    )


def build_telegram_help_reply(*, web_research_enabled: bool = True) -> str:
    """``/help`` — identical to a capabilities-help turn in ``hearth_daemon.session``."""
    from hearth_nb.capabilities_help import build_capabilities_help_reply

    return build_capabilities_help_reply(web_research_enabled=web_research_enabled)