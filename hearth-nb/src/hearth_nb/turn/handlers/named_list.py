"""Read an explicitly named list from storage before the model can answer from history."""

from __future__ import annotations

import json
import re

from nanobot.agent.tools.registry import is_tool_error_result

from hearth_nb.action_verify import ToolResultRecord
from hearth_nb.intent_router import TurnIntent
from hearth_nb.lists.runtime import nb_lists_enabled, nb_named_list_read_enabled
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult

_READ_TOOL = "read_list"
_EXPLICIT_READ = re.compile(
    r"(?:what(?:['’]s| is) on|show) (?:my|the) "
    r"(?P<name>(?:(?!(?:and|or|then)\b)\w[\w'’-]* ){1,3})list[?!.]?",
    re.IGNORECASE,
)


class NamedListReadHandler:
    name = "named_list_read"

    def match(self, ctx: TurnContext) -> bool:
        return (
            ctx.turn_route.turn_intent == TurnIntent.NAMED_LIST
            and ctx.turn_route.tool_allowlist == frozenset({_READ_TOOL})
            and ctx.registry.has(_READ_TOOL)
            and nb_lists_enabled()
            and nb_named_list_read_enabled()
            and ctx.doc_view is None
            and not ctx.file_context
            and ctx.model_user_text is None
        )

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        match = _EXPLICIT_READ.fullmatch(ctx.user_text.strip())
        if match is None:
            return None
        args = {"list_name": match["name"].strip()}
        result = await ctx.registry.execute(_READ_TOOL, args)
        body = str(result)
        failed = is_tool_error_result(result)
        ctx.state.tool_results.append(
            ToolResultRecord(
                _READ_TOOL,
                body,
                "error" if failed else "ok",
                outcome="failed" if failed else "success",
                source="code",
            )
        )
        assert ctx.tracing_hook is not None
        ctx.tracing_hook.record_code_invoked_tool(_READ_TOOL, arguments=json.dumps(args), result=body)
        return HandlerResult(
            reply="I couldn't read your list." if failed else body,
            run_finalize_reply=True,
            record_why=True,
            reset_pref_memory=True,
            reset_fetch=True,
            reset_briefing=True,
        )
