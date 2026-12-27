"""Ask for a digest of made-up newsletters through chat (HEA-536). The mailbox is a stand-in, and any web request or mailbox change fails the case.

In CI the model's summaries are recorded; a local run asks the real model.
"""

import os
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch


@contextmanager
def use_newsletters_eval_fixture(metadata):
    script = metadata.get("newsletters")
    if not script:
        yield None
        return

    import httpx

    from hearth_nb import research_ollama
    from hearth_nb.app import chat
    from hearth_nb.mail import newsletters, runtime
    from hearth_nb.settings import reload_settings

    recorded = deque()
    ask, send = research_ollama.ollama_json_chat, httpx.AsyncClient.send
    sent = []

    async def respond(settings, *, model_cls, **kwargs):
        if model_cls is not newsletters._Digest:
            return await ask(settings, model_cls=model_cls, **kwargs)
        sent.append(kwargs["user"])
        if os.environ.get("HEARTH_EVAL_HERMETIC_ONLY"):
            return model_cls(summary=recorded.popleft())
        return await ask(settings, model_cls=model_cls, **kwargs)

    async def local_only(self, request, **kwargs):
        assert request.url.host in {"127.0.0.1", "localhost", "::1"}, f"A digest must not open {request.url}"
        return await send(self, request, **kwargs)

    def message(i, row):
        when = datetime.now(timezone.utc) - timedelta(days=row["day"], minutes=i)
        headers = [f"From: {row['from']}", f"Subject: {row['subject']}", "Content-Type: text/plain; charset=utf-8"]
        if row.get("bulk", True):
            headers.append("List-Unsubscribe: <https://leave.example/now?id=1>, <mailto:leave@list.example>")
        return runtime.MailMessageRow(str(i), row["from"], row["subject"], when.isoformat(), read=False, body="\n".join(headers) + "\n\n" + row["body"])

    async def replay(settings, gate, chat_id):
        """Turns: ``say``, then ``reply`` and ``any`` phrases to find and ``never`` phrases that must not appear in the reply or reach the model."""
        recorded.clear()
        recorded.extend(script["structured"])
        backend = runtime.FakeMailBackend(tuple(message(i, row) for i, row in enumerate(script["mail"])))
        before = backend.messages
        runtime.set_mail_backend_for_tests(backend)
        newsletters._LISTS.clear()
        try:
            with patch.dict(os.environ, {"HEARTH_NB_MAIL_READ_ENABLED": "1", "HEARTH_USER_TIMEZONE": "America/New_York"}), \
                    patch.object(research_ollama, "ollama_json_chat", respond), patch.object(httpx.AsyncClient, "send", local_only):
                reload_settings()
                for turn in script["turns"]:
                    sent.clear()
                    reply = await chat(turn["say"], settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                    low = reply.casefold()
                    assert not (gone := [one for one in turn.get("reply", ()) if one.casefold() not in low]), (turn["say"], gone, reply)
                    assert all(any(one.casefold() in low for one in group) for group in turn.get("any", ())), (turn["say"], turn["any"], reply)
                    assert not (extra := [one for one in turn.get("never", ()) if one.casefold() in low]), (turn["say"], extra, reply)
                    assert not [one for one in turn.get("never", ()) for prompt in sent if one.casefold() in prompt.casefold()], "Unwanted text reached the model"
                    assert backend.messages == before and not backend.drafts, "A digest must not change the mailbox"
                    assert gate.get_pending(chat_id) is None
        finally:
            newsletters._LISTS.clear()
            runtime.reset_mail_backend_for_tests()
        if os.environ.get("HEARTH_EVAL_HERMETIC_ONLY"):
            assert not recorded, "Unused recorded answers"

    try:
        yield replay
    finally:
        reload_settings()
