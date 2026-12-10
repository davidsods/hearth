"""HEA-258: connect / disconnect Google before URL prefetch."""

from __future__ import annotations

from hearth_nb.google.connect_turn import handle_google_connect_turn, parse_google_connect_intent
from hearth_nb.google.flags import nb_google_connect_enabled
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class GoogleConnectHandler:
    name = "google_connect_early"

    def match(self, ctx: TurnContext) -> bool:
        if not nb_google_connect_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return parse_google_connect_intent(ctx.user_text) is not None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = handle_google_connect_turn(ctx.user_text)
        if reply is None:
            return None
        return HandlerResult(
            reply=redact_secrets(reply),
            run_finalize_reply=True,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
        )