"""A tool-free Ollama lane with whole-step SQLite checkpoints."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from functools import wraps
from pathlib import Path

import httpx

from hearth_nb.approvals_store import any_live_approval
from hearth_nb.flags import is_flag_enabled
from hearth_nb.ollama_client import _ollama_root
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.store.db import get_hearth_db

from .power import power_block_reason

FLAG = "HEARTH_NB_IDLE_BACKGROUND_ENABLED"
_MAX_PROMPT_CHARS = 4000
_LOG = logging.getLogger(__name__)
_ACTIVE: IdleScheduler | None = None


class IdleScheduler:
    def __init__(
        self, settings, *, cooldown: float = 120, clock=time.monotonic,
        power: Callable[[], str | None] = power_block_reason,
    ) -> None:
        from hearth_nb.app import require_loopback_ollama_url
        self.data_dir = settings.data_dir.resolve()
        self.url = _ollama_root(require_loopback_ollama_url(settings.ollama_base_url)) + "/api/generate"
        self.model = settings.ollama_model
        self.cooldown, self.clock, self.power = cooldown, clock, power
        self._composer_activity = self.data_dir / "nb" / "mac-composer-activity"
        # A marker left by a previous session is only the starting baseline.
        self._composer_mtime: int | None
        try:
            self._composer_mtime = self._composer_activity.stat().st_mtime_ns
        except OSError:
            self._composer_mtime = None
        self.db = sqlite3.connect(get_hearth_db(settings.data_dir).path, timeout=0)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            "CREATE TABLE IF NOT EXISTS idle_control (id INTEGER PRIMARY KEY, paused INTEGER);"
            "CREATE TABLE IF NOT EXISTS idle_jobs (id TEXT PRIMARY KEY, prompts TEXT, results TEXT, step INTEGER);"
        )
        self.foreground = 0
        self.queued: Callable[[], bool] = lambda: False
        self.ready_at = clock() + cooldown
        self.pending = False
        self.step: asyncio.Task[None] | None = None
        self.recurring_job: Callable[[], Awaitable[None]] | None = None
        self.recurring_at = self.ready_at

    def submit(self, job_id: str, prompts: tuple[str, ...]) -> bool:
        """Register a stable job ID and up to eight short, tool-free inference steps."""
        if not 0 < len(job_id) <= 128 or not 1 <= len(prompts) <= 8 or any(
            not isinstance(prompt, str) or not 0 < len(prompt) <= _MAX_PROMPT_CHARS for prompt in prompts
        ):
            raise ValueError("Invalid background job")
        prompts_json = json.dumps([redact_secrets(prompt)[:_MAX_PROMPT_CHARS] for prompt in prompts])
        with self.db:
            return self.db.execute(
                "INSERT OR IGNORE INTO idle_jobs SELECT ?, ?, '[]', 0 WHERE "
                "(SELECT count(*) FROM idle_jobs WHERE step < json_array_length(prompts)) < 32",
                (job_id, prompts_json),
            ).rowcount == 1

    @property
    def running(self) -> bool:
        return self.step is not None and not self.step.done() and not self.step.cancelling()

    def interrupt(self) -> asyncio.Task[None] | None:
        if (step := self.step) is not None and not step.done() and not step.cancelling():
            step.cancel()
            return step
        return step if step is not None and not step.done() else None

    def eligible(self) -> bool:
        # The writer touches an empty file on edits and draft clear. Use its mtime
        # only as a change signal, keeping the cooldown on the monotonic clock.
        try:
            mtime = self._composer_activity.stat().st_mtime_ns
        except OSError:
            pass
        else:
            if mtime != self._composer_mtime:
                self._composer_mtime = mtime
                self.ready_at = self.clock() + self.cooldown
        pending = any_live_approval(self.db)
        if self.pending and not pending:
            self.ready_at = self.clock() + self.cooldown
        self.pending = pending
        return (
            not self.foreground and not self.queued() and not pending
            and self.clock() >= self.ready_at
            and not self.db.execute("SELECT 1 FROM idle_control WHERE id=1 AND paused=1").fetchone()
        )

    async def tick(self) -> None:
        if not self.eligible():
            self.interrupt()
            return
        if self.step is not None and not self.step.done():
            if self.running and await asyncio.to_thread(self.power):
                self.interrupt()
            return
        job = self.db.execute(
            "SELECT id, prompts, step FROM idle_jobs "
            "WHERE step < json_array_length(prompts) ORDER BY rowid LIMIT 1"
        ).fetchone()
        recurring = self.recurring_job if self.clock() >= self.recurring_at else None
        if (job is not None or recurring is not None) and not await asyncio.to_thread(self.power) and self.eligible():
            if recurring is not None:
                # Give periodic reads a turn even if an Ollama step keeps retrying.
                self.recurring_at = self.clock() + 30
                self.step = asyncio.create_task(self._run_recurring(recurring))
            elif job is not None:
                self.step = asyncio.create_task(self._run_step(*job))

    async def _run_recurring(self, job: Callable[[], Awaitable[None]]) -> None:
        try:
            await job()
        except (OSError, TimeoutError, ValueError, sqlite3.Error) as exc:
            _LOG.warning("Recurring background step will retry: %s", type(exc).__name__)

    async def _run_step(self, job_id: str, prompts: str, step: int) -> None:
        try:
            async with asyncio.timeout(25), httpx.AsyncClient(trust_env=False, timeout=None) as client:
                response = await client.post(self.url, json={
                    "model": self.model, "prompt": json.loads(prompts)[step], "stream": False,
                    "think": False, "options": {"num_predict": 128},
                }, headers={"Connection": "close"})
                response.raise_for_status()
                body = response.json()
                if not isinstance(body, dict) or body.get("done") is not True or not isinstance(body.get("response"), str):
                    raise ValueError("Incomplete Ollama step")
            if not await asyncio.to_thread(self.power) and self.eligible():
                with self.db:
                    self.db.execute(
                        "UPDATE idle_jobs SET step=step+1, results=json_insert(results, '$[#]', ?) WHERE id=? AND step=?",
                        (redact_secrets(body["response"])[:4096], job_id, step),
                    )
        except (httpx.HTTPError, TimeoutError, ValueError, sqlite3.Error) as exc:
            _LOG.warning("Background step will retry: %s", type(exc).__name__)

    async def run(self) -> None:
        register_startup_job = True
        while True:
            try:
                if register_startup_job:
                    # Exercise the production lane once per database with no user data.
                    self.submit("scheduler-readiness-v1", ("Reply with the single word READY.",))
                    register_startup_job = False
                await self.tick()
            except sqlite3.Error:
                self.interrupt()
            await asyncio.sleep(1)


def active_scheduler(data_dir: Path | None) -> IdleScheduler | None:
    if _ACTIVE is not None and data_dir is not None and _ACTIVE.data_dir == data_dir.resolve():
        return _ACTIVE
    return None


@asynccontextmanager
async def serve(settings):
    global _ACTIVE
    lane = None
    try:
        if is_flag_enabled(FLAG):
            from hearth_nb import opportunities
            from hearth_nb.memory.knowledge_crawl import register

            raw = os.environ.get("HEARTH_NB_IDLE_BACKGROUND_COOLDOWN_SECONDS", "120")
            lane = IdleScheduler(settings, cooldown=int(raw) if raw.isdecimal() else 120)
            register(lane)
            opportunities.register(lane, settings)
    except (OSError, sqlite3.Error) as exc:
        _LOG.warning("Background thinking could not start: %s", type(exc).__name__)
    if lane is None:
        yield None
        return
    _ACTIVE = lane
    worker = asyncio.create_task(lane.run())
    try:
        yield lane
    finally:
        _ACTIVE = None
        worker.cancel()
        await asyncio.gather(*(task for task in (worker, lane.interrupt()) if task), return_exceptions=True)
        lane.db.close()


@asynccontextmanager
async def foreground(data_dir: Path | None):
    if (lane := active_scheduler(data_dir)) is None:
        yield False
        return
    lane.foreground += 1
    was_running = lane.running
    try:
        if step := lane.interrupt():
            await asyncio.shield(asyncio.gather(step, return_exceptions=True))
        yield was_running
    finally:
        lane.foreground -= 1
        lane.ready_at = lane.clock() + lane.cooldown


def prioritize_update(method):
    @wraps(method)
    async def wrapped(channel, update, *args, **kwargs):
        data_dir = getattr(getattr(channel, "_settings", None), "data_dir", None)
        if active_scheduler(data_dir) is not None:
            message = getattr(update, "effective_message", None) or getattr(update, "message", None)
            chat_id = getattr(message, "chat_id", None) or getattr(getattr(message, "chat", None), "id", None)
            if channel.is_allowed(str(chat_id)):
                async with foreground(data_dir):
                    return await method(channel, update, *args, **kwargs)
        return await method(channel, update, *args, **kwargs)
    return wrapped
