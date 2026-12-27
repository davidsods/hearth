"""Save synthetic pages, take them offline, then search, ask, summarize and delete (HEA-535).

In CI the model's answers are recorded; a local run asks the real model.
"""

import os
from collections import deque
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


@contextmanager
def use_saved_articles_eval_fixture(metadata):
    script = metadata.get("saved_articles")
    if not script:
        yield None
        return

    from hearth_nb import research_ollama, saved_articles, web_search_runtime
    from hearth_nb.app import chat
    from hearth_nb.settings import reload_settings
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
    from hearth_nb.store.db import drop_hearth_db_handle

    recorded = deque(script["structured"])
    ask = research_ollama.ollama_json_chat

    async def respond(settings, *, model_cls, **kwargs):
        if model_cls not in {saved_articles._Answer, saved_articles._Points}:
            return await ask(settings, model_cls=model_cls, **kwargs)
        return model_cls.model_validate(recorded.popleft())

    async def replay(settings, gate, chat_id):
        """Turns: ``say`` with ``reply`` and ``never`` phrases, then how many articles and files exist. Each page opens once, then it is gone."""
        online = dict(script["pages"])

        async def fetch(url, *, max_bytes=None):
            assert url in online, f"unexpected fetch of {url}"
            return web_search_runtime.HttpsFetchResult(ok=True, text=online.pop(url), final_url=url)

        with TemporaryDirectory(prefix="hea535-") as temporary:
            root = Path(temporary).resolve()
            env = {"HEARTH_NB_SAVED_ARTICLES_ENABLED": "1", "HEARTH_WEB_RESEARCH_ENABLED": "1", "HEARTH_USER_TIMEZONE": "America/New_York", "HEARTH_HEARTH_DB": str(root / "hearth.db")}
            answers = patch("hearth_nb.research_ollama.ollama_json_chat", respond if os.environ.get("HEARTH_EVAL_HERMETIC_ONLY") else ask)
            saved_articles._SESSIONS.clear()
            try:
                with patch.dict(os.environ, env), answers, patch("hearth_nb.web_search_runtime.fetch_https_page_result", fetch):
                    reload_settings()
                    local = replace(settings, data_dir=root)
                    library = saved_articles._Store(data_dir=root, owner="owner")
                    for turn in script["turns"]:
                        pending = gate.get_pending(chat_id)
                        text = f"{turn['say']}:{pending.action_id}" if pending and turn["say"] in {"yes", "no"} else turn["say"]
                        reply = await chat(text, settings=local, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                        low = reply.casefold()
                        assert all(phrase.casefold() in low for phrase in turn.get("reply", ())), reply
                        assert not any(phrase.casefold() in low for phrase in turn.get("never", ())), reply
                        files = [file.read_text(encoding="utf-8") for file in sorted((root / "nb" / "saved-articles").glob("*.md"))]
                        assert (library.count(), len(files)) == (turn["saved"], turn["saved"]), (library.count(), len(files), reply)
                        assert all(any(phrase in file for file in files) for phrase in turn.get("files", ())), files
                        now = gate.get_pending(chat_id)
                        assert bool(now) == bool(turn.get("asks")), reply
                        if now:
                            mark_confirm_delivered_after_send(gate, chat_id, now.action_id, user_id=chat_id, sent_text=reply)
                    assert not online, "Unused pages"
            finally:
                saved_articles._SESSIONS.clear()
                drop_hearth_db_handle(root / "hearth.db")
                gate.clear(chat_id)  # repeats share one approval store
        if os.environ.get("HEARTH_EVAL_HERMETIC_ONLY"):
            assert not recorded, "Unused recorded answers"

    try:
        yield replay
    finally:
        reload_settings()
