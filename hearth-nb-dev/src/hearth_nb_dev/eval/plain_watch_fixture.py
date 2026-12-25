"""Replay plain-English watch evals: synthetic page, scripted model verdicts, fake clock (HEA-494)."""

import os
from collections import deque
from contextlib import contextmanager
from unittest.mock import patch


@contextmanager
def use_plain_watch_eval_fixture(metadata, work_dir):
    script = metadata.get("plain_watch")
    if not script:
        yield None
        return

    from hearth_nb.app import chat
    from hearth_nb.browser import backend as browser
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
    from hearth_nb.watch import service as watch

    now, sent, page, calls = [1_797_872_400.0], [], [script["page"], script.get("rendered")], []
    responses = deque(script.get("structured", ()))

    class Browser(browser.BrowserBackend):
        page = None

        async def open_url(self, url, *, tool, scope):
            calls.append("open")
            return browser.BrowserPageState(url=url, html=page[1]) if page[1] else "TOOL_ERROR: synthetic"

        async def close(self):
            calls.append("close")

    async def respond(settings, *, model_cls, **kwargs):
        return model_cls.model_validate(responses.popleft())

    async def fetch(url):
        return page[0]

    async def deliver(chat_id, body):
        sent.append(body)

    data_dir = work_dir / "nb-plain-watch"
    service = watch.WatchService(data_dir, fetch=fetch, deliver=deliver, clock=lambda: now[0])

    async def seed(settings, chat_id):
        for row in service.list_for_chat(chat_id):  # repeats share one data folder
            service.remove(row["id"])

    async def replay(settings, gate, chat_id):
        """Turns: ``say`` + ``reply`` phrases and ``saved`` count, or a new ``page``/``rendered`` + the ``sent`` phrases per message."""
        reply = ""
        for turn in script.get("turns", ()):
            if "say" in turn:
                if pending := gate.get_pending(chat_id):
                    mark_confirm_delivered_after_send(gate, chat_id, pending.action_id, user_id=chat_id, sent_text=reply)
                reply = await chat(turn["say"], settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                assert all(phrase in reply for phrase in turn["reply"]), reply
                assert len(service.list_for_chat(chat_id)) == turn["saved"]
                continue
            page[:] = turn.get("page", page[0]), turn.get("rendered", page[1])
            sent.clear()
            now[0] += 3601
            await service.check_due()
            wanted = turn.get("sent", [])
            assert len(sent) == len(wanted), sent
            assert all(phrase in body for body, phrases in zip(sent, wanted, strict=True) for phrase in phrases), sent
        assert not responses, "Unused structured responses"
        assert bool(calls) == bool(script.get("rendered")), calls

    env = {"HEARTH_DATA_DIR": str(data_dir), "HEARTH_WEB_RESEARCH_ENABLED": "true", "HEARTH_NB_BROWSER_ENABLED": "1" if script.get("rendered") else "0"}
    env |= {f"HEARTH_NB_{name}_ENABLED": "1" for name in ("WATCH_PAGE", "PERSISTED_APPROVALS")}
    browser.set_browser_backend_for_tests(Browser())
    try:
        with patch.dict(os.environ, env), patch.object(watch, "_ACTIVE", service), patch("hearth_nb.research_ollama.ollama_json_chat", respond):
            yield seed, replay
    finally:
        browser.set_browser_backend_for_tests(None)
