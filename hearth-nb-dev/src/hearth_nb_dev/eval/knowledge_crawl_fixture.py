"""Drive two idle Contacts snapshots with synthetic data before the chat turn."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hearth_nb.idle_scheduler import IdleScheduler
from hearth_nb.memory import bootstrap, knowledge_crawl
from hearth_nb.memory_review import handle_memory_turn
from hearth_nb.notebook.runtime import notebook_backend_from_env


async def run_knowledge_crawl_fixture(settings, fixture) -> None:
    def snapshot(rows):
        facts = []
        for identifier, name, role in rows:
            labelled = SimpleNamespace(identifier=lambda: identifier, label=lambda: role,
                                       value=lambda: SimpleNamespace(name=lambda: name))
            if fact := knowledge_crawl._relationship(labelled):
                facts.append(fact)
        return facts

    lane = IdleScheduler(settings, cooldown=0, power=lambda: None)
    try:
        with lane.db:
            # The harness resets people between repeats but does not know these checkpoints.
            knowledge_crawl._schema(lane.db)
            lane.db.execute("DELETE FROM knowledge_contacts_seen")
            lane.db.execute("DELETE FROM storage_meta WHERE key=?", (knowledge_crawl._BASELINE,))
            lane.db.execute("INSERT OR IGNORE INTO storage_meta VALUES (?, 'yes')", (bootstrap._MARKER,))
            knowledge_crawl.protect_bootstrap_contacts(lane.db, fixture.get("reviewed", ()))
        knowledge_crawl.register(lane)

        async def tick(rows):
            with patch.object(knowledge_crawl, "_snapshot", AsyncMock(return_value=rows)):
                lane.recurring_at = lane.clock()
                await lane.tick()
                await lane.step

        await tick(snapshot(fixture.get("baseline", ())))
        new = snapshot(fixture.get("new", ()))
        await tick(new)
        if name := fixture.get("forget"):
            store = notebook_backend_from_env(settings.data_dir)
            token = knowledge_crawl.contacts_memory_access.set(True)
            try:
                handle_memory_turn(store, "eval-crawl", f"Forget {name}")
                handle_memory_turn(store, "eval-crawl", "Yes")
            finally:
                knowledge_crawl.contacts_memory_access.reset(token)
            await tick(new)
    finally:
        lane.db.close()
