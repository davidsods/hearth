"""Answer direct browser sign-in inventory questions in private chat."""

from __future__ import annotations

import asyncio
import re

from hearth_nb.browser.profile import list_signed_in_sites
from hearth_nb.browser.runtime import signed_in_profile_turn_refusal
from hearth_nb.flags import flag_env_value, nb_browser_signed_in_profile_enabled
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.turn.context import TurnContext

_LIST_REQUEST = re.compile(
    r"(?:which|what) (?:sites|websites) (?:are you|is hearth) signed in to[?.]?",
    re.IGNORECASE,
)


def requests_site_sessions(ctx: TurnContext) -> bool:
    text = " ".join(ctx.user_text.split())
    return _LIST_REQUEST.fullmatch(text) is not None


async def list_site_sessions_reply(ctx: TurnContext) -> str:
    if scheduled_run_active():
        return "Browser sign-ins are unavailable in scheduled turns."
    if not flag_env_value("HEARTH_NB_BROWSER_SITE_SESSIONS_CHAT_ENABLED"):
        return "Browser sign-in lists are turned off."
    if not nb_browser_signed_in_profile_enabled():
        return "The signed-in Hearth browser is turned off."
    if signed_in_profile_turn_refusal() or (ctx.trace_channel == "telegram" and not ctx.prefetch_eligible):
        return "Ask from a typed message in your private chat to see browser sign-ins."

    inventory = await asyncio.to_thread(list_signed_in_sites)
    if inventory.status == "ok":
        return "\n".join(inventory.domains) or "Hearth has no saved browser sign-ins."
    if inventory.status == "busy":
        return "Close the Hearth browser and ask again to see its sign-ins."
    return "Hearth couldn't read its saved browser sign-ins."
