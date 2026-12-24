"""Run follow-through chat turns with an isolated database and a simulated clock."""

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nanobot.cron import service as cron
from nanobot.providers.base import LLMResponse

from hearth_nb import app, follow_through, intent_router, settings
from hearth_nb.store.db import drop_hearth_db_handle
from hearth_nb.turn_policy import TurnRoute


async def run_follow_through_fixture(data_dir: Path, prompt: str, fixture: dict) -> str:
    assert follow_through.enabled(), "The synthetic follow-through case must opt in"
    db_path = data_dir / "nb" / "hearth.db"
    fixture_settings = settings.get_settings().model_copy(update={"hearth_db": str(db_path)})
    chat_settings = app.HearthSettings("http://localhost:11434", "fake", 4096, "", "5m", False, None, data_dir)
    now_ms = int(datetime(2035, 1, 1, 12, tzinfo=timezone.utc).timestamp() * 1000)
    deliver = AsyncMock()
    scheduler = follow_through.FollowThroughScheduler(data_dir, deliver)
    opts = dict(settings=chat_settings, chat_id="17", user_id="101", trace_channel="telegram")

    async def verify_delivery(delay_seconds: int) -> str:
        nonlocal now_ms
        job, = scheduler.cron.list_jobs()
        assert job.schedule.at_ms == now_ms + delay_seconds * 1000
        now_ms = job.schedule.at_ms - 1
        await scheduler.cron._run_timer()
        deliver.assert_not_awaited()
        now_ms += 1
        await scheduler.cron._run_timer()
        await scheduler.fire(job)
        deliver.assert_awaited_once()
        assert scheduler.cron.list_jobs() == []
        chat, body = deliver.await_args.args
        assert chat == opts["chat_id"]
        return body

    with (
        patch.object(settings, "get_settings", return_value=fixture_settings),
        patch.object(follow_through, "_scheduler", scheduler),
        patch.object(follow_through, "time", SimpleNamespace(time=lambda: now_ms / 1000)),
        patch.object(cron, "_now_ms", side_effect=lambda: now_ms),
        patch.object(intent_router, "resolve_turn_route", AsyncMock(return_value=TurnRoute())),
        patch.object(app.HearthOllamaProvider, "chat_stream_with_retry", AsyncMock(
            return_value=LLMResponse(content="Synthetic model fallback."),
        )),
        patch("nanobot.utils.token_encoding.warmup_token_encoding"),
    ):
        try:
            await scheduler.start()
            reply_target = None
            if setup := fixture.get("setup_reminder"):
                assert "Reminder set" in await app.chat(setup, **opts, source_message_id="1")
                reply_target = await verify_delivery(fixture["delay_seconds"])
            reply = await app.chat(prompt, **opts, source_message_id="2", reply_target_text=reply_target)
            if setup:
                with follow_through._store(data_dir) as conn:
                    rows = conn.execute(
                        "SELECT response, closed FROM follow_through_responses "
                        "JOIN follow_through_items ON follow_through_items.id=follow_through_responses.item_id"
                    ).fetchall()
                    expected = [(prompt, 0)] if fixture.get("expect_response", True) else []
                    assert [tuple(row) for row in rows] == expected
            elif (delay := fixture.get("delay_seconds")) is not None:
                await verify_delivery(delay)
            assert scheduler.cron.list_jobs() == []
            return reply
        finally:
            scheduler.cron.stop()
            drop_hearth_db_handle(db_path)
