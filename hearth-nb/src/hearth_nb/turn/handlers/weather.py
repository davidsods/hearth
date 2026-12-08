from __future__ import annotations

from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult
from hearth_nb.weather_turn import apply_weather_time_early_reply


class WeatherHandler:
    name = "weather_early"

    def match(self, ctx: TurnContext) -> bool:
        return True

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        weather_early = await apply_weather_time_early_reply(ctx.user_text)
        if weather_early is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool("weather_time", result=weather_early.reply)
        return HandlerResult(
            reply=weather_early.reply,
            run_finalize_reply=True,
            record_why=True,
        )