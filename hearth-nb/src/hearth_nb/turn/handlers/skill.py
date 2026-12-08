from __future__ import annotations

from hearth_nb.skill_turn import apply_skill_turn_before_agent
from hearth_nb.skills import loader as skill_loader
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class SkillEarlyHandler:
    name = "skill_early"

    def match(self, ctx: TurnContext) -> bool:
        return skill_loader.skills_enabled_from_env()

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        assert ctx.tracing_hook is not None
        skill_rt = skill_loader.skill_runtime_for_data_dir(ctx.settings.data_dir)
        skill_setup = await apply_skill_turn_before_agent(
            ctx.user_text,
            settings=ctx.settings,
            registry=ctx.registry,
            skill_registry=skill_rt.registry,
            tracing_hook=ctx.tracing_hook,
            approval_gate=ctx.approval_gate,
            chat_id=ctx.chat_id,
        )
        if skill_setup.early_reply is not None:
            return HandlerResult(
                reply=skill_setup.early_reply,
                run_finalize_reply=True,
                reset_pref_memory=True,
                record_why=True,
            )
        if skill_setup.model_user_text is not None:
            ctx.user_message_for_model = skill_setup.model_user_text
        return None