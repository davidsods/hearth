"""Deterministic conversational controls for background thinking."""

import asyncio
import re

from hearth_nb.flags import is_flag_enabled
from hearth_nb.store.db import get_hearth_db

from . import FLAG, active_scheduler


def control_intent(text: str) -> str | None:
    if not is_flag_enabled(FLAG) or "\n" in text.strip():
        return None
    words = re.findall(r"[a-z]+(?:'[a-z]+)?", text.lower())
    while words and words[0] in {"please", "hearth"}:
        words.pop(0)
    words = words[:-1] if words[-1:] == ["please"] else words
    if words[:2] in (["can", "you"], ["could", "you"], ["would", "you"]):
        words = words[2:]
    topics = {"background", "idle"}
    activities = {"background", "idle", "thinking", "working", "work", "in", "the", "your", "again", "jobs"}
    from hearth_nb.memory.knowledge_crawl import FLAG as CRAWL_FLAG

    if is_flag_enabled(CRAWL_FLAG):
        topics.add("crawl")
        activities.update({"learning", "knowledge", "crawl", "my"})
    if not topics.intersection(words):
        return None
    verb, *topic = words
    if verb in {"is", "are", "status", "what's"} and set(topic) <= (
        activities | {"hearth", "you", "doing", "anything", "currently", "of", "on", "my", "paused", "running"}
    ):
        return "status"
    if set(topic) <= activities and verb in {"pause", "stop", "suspend", "resume", "restart", "continue", "start"}:
        return "pause" if verb in {"pause", "stop", "suspend"} else "resume"
    return None


async def control_reply(data_dir, action: str, *, was_running: bool = False) -> str:
    lane = active_scheduler(data_dir)
    handle = get_hearth_db(data_dir)
    with handle.lock, handle.conn as db:
        db.execute("CREATE TABLE IF NOT EXISTS idle_control (id INTEGER PRIMARY KEY, paused INTEGER)")
        if action != "status":
            db.execute("INSERT OR REPLACE INTO idle_control VALUES (1, ?)", (int(action == "pause"),))
        paused = db.execute("SELECT 1 FROM idle_control WHERE id=1 AND paused=1").fetchone()
    if paused:
        return "Background thinking is paused until you ask me to resume it."
    reason = await asyncio.to_thread(lane.power) if lane else None
    if reason:
        return f"Background thinking is paused because {reason}."
    if was_running or (lane and lane.running):
        return "I was working in the background when your message arrived."
    return "Background thinking is waiting until your work is done and Hearth is idle."
