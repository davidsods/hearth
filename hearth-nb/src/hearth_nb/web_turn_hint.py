"""HEA-517: remind the model to search on a routed web turn that did not name the web."""

from __future__ import annotations

from hearth_nb.explicit_web_search import web_lookup_restricted
from hearth_nb.flags import flag_env_value
from hearth_nb.intent_router import TurnIntent
from hearth_nb.research_url_policy import urls_from_user_text
from hearth_nb.secret_redaction import redact_credentials
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.tool_prepare import SEARCH_WEB_TOOL_NAME
from hearth_nb.turn_policy import TurnRoute

WEB_TURN_HINT = (
    "Your first action on this request must be a search_web tool call. In query, use only "
    "the public topic from the request, including its location or timeframe if specified. "
    "Search even if you think you know the answer. This includes weather forecasts, latest "
    "releases, recent race results, news, and direct requests to search. Wait for the results "
    "and base your answer on them. If they do not verify the answer, say you could not verify it."
)


def web_turn_hint(route: TurnRoute, user_text: str) -> str | None:
    """A one-line reminder for the model; it never runs a search itself.

    The router already chose web_research and offered search_web, so the model decides
    whether to call it. The hint is withheld whenever the user ruled out the public web,
    asked to keep the query local or wait, pasted a URL, or the text carries a credential.
    """
    if (
        not flag_env_value("HEARTH_NB_WEB_TURN_HINT_ENABLED")
        or in_media_caption_turn()
        or route.turn_intent != TurnIntent.WEB_RESEARCH
        or SEARCH_WEB_TOOL_NAME not in (route.tool_allowlist or ())
        or urls_from_user_text(user_text)
        or web_lookup_restricted(user_text)
        or redact_credentials(user_text) != user_text
    ):
        return None
    return WEB_TURN_HINT
