"""Replay quiet-hours evals: scripted model answers, fake clock and synthetic proactive messages (HEA-493)."""

import os
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo


@contextmanager
def use_quiet_hours_eval_fixture(metadata, work_dir):
    script = metadata.get("quiet_hours")
    if not script:
        yield None
        return

    from hearth_nb.app import chat
    from hearth_nb.quiet_hours import QuietGate

    tz = ZoneInfo("America/New_York")
    responses = deque(script.get("structured", ()))

    async def respond(settings, *, model_cls, **kwargs):
        return model_cls.model_validate(responses.popleft())

    async def replay(settings, gate, chat_id):
        """Steps: ``at`` moves the clock, ``send`` is a proactive message, ``say`` is a user turn."""
        sent, now = [], [0.0]

        async def deliver(chat, body):
            assert chat == chat_id
            sent.append(body)

        quiet = QuietGate(settings, deliver, clock=lambda: now[0])
        proactive = quiet.wrap(deliver)
        for step in script["steps"]:
            if "at" in step:
                now[0] = datetime.fromisoformat(step["at"]).replace(tzinfo=tz).timestamp()
            if "send" in step:
                await proactive(chat_id, step["send"])
            if "say" in step:
                reply = await chat(step["say"], settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                assert step["reply"] in reply, reply
            await quiet.tick()
            assert sent == step["sent"], sent
            sent.clear()
        assert not responses, "Unused structured responses"

    with (
        patch.dict(os.environ, {"HEARTH_DATA_DIR": str(work_dir / "nb-quiet-hours"), "HEARTH_USER_TIMEZONE": tz.key}),
        patch("hearth_nb.research_ollama.ollama_json_chat", respond),
    ):
        yield replay
