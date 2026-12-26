"""Structure synthetic meeting notes, then follow up with fake Notes, Reminders and Mail (HEA-534).

In CI the model's answers are recorded; a local run asks the real model.
"""

import json
import os
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

FLAGS = ("MEETING_NOTES", "APPLE_REMINDERS", "APPLE_NOTES", "APPLE_NOTES_WRITE", "MAIL_READ", "MAIL_DRAFT")


@contextmanager
def use_meeting_notes_eval_fixture(metadata):
    script = metadata.get("meeting_notes")
    if not script:
        yield None
        return

    from hearth_nb import apple_reminders, meeting_notes, research_ollama
    from hearth_nb.app import chat
    from hearth_nb.mail import runtime
    from hearth_nb.mail.fixture import FixtureMailBackend, fixture_outbox_path
    from hearth_nb.settings import reload_settings
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
    from hearth_nb.tools import apple_notes

    recorded = deque(script["structured"])
    ask = research_ollama.ollama_json_chat

    async def respond(settings, *, model_cls, **kwargs):
        if model_cls is not meeting_notes._Found:
            return await ask(settings, model_cls=model_cls, **kwargs)
        return model_cls.model_validate(recorded.popleft())

    async def replay(settings, gate, chat_id):
        """Turns: ``say`` with ``reply`` and ``never`` phrases, then every reminder, note and draft that exists."""
        with TemporaryDirectory(prefix="hea534-") as temporary:
            root = Path(temporary).resolve()
            folder = root / "allowed"
            folder.mkdir()
            for name, text in script.get("files", {}).items():
                (folder / name).write_text(text, encoding="utf-8")
            (root / "private.txt").write_text("OUTSIDE-TEXT", encoding="utf-8")
            reminders = apple_reminders.FakeAppleRemindersBackend()
            env = {f"HEARTH_NB_{name}_ENABLED": "1" for name in FLAGS} | {
                "HEARTH_USER_TIMEZONE": "America/New_York", "HEARTH_FILE_SEARCH_ROOTS": str(folder), "HEARTH_NB_FILE_READ": "1"}
            apple_reminders.set_apple_reminders_backend_for_tests(reminders)
            apple_notes.set_apple_notes_fixture_for_tests(())
            runtime.set_mail_backend_for_tests(FixtureMailBackend(mailbox_path=root / "none.json", data_dir=root))
            meeting_notes._SESSIONS.clear()
            answers = patch("hearth_nb.research_ollama.ollama_json_chat", respond if os.environ.get("HEARTH_EVAL_HERMETIC_ONLY") else ask)
            try:
                with patch.dict(os.environ, env), answers:
                    reload_settings()
                    for turn in script["turns"]:
                        pending = gate.get_pending(chat_id)
                        text = f"{turn['say']}:{pending.action_id}" if pending and turn["say"] in {"yes", "no"} else turn["say"]
                        reply = await chat(text.replace("{outside}", str(root / "private.txt")), settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                        low = reply.casefold()
                        assert all(phrase.casefold() in low for phrase in turn.get("reply", ())), reply
                        assert not any(phrase.casefold() in low for phrase in ("OUTSIDE-TEXT", *turn.get("never", ()))), reply
                        outbox = fixture_outbox_path(root)
                        drafts = list(json.loads(outbox.read_text())["drafts"].values()) if outbox.exists() else []
                        made = {"reminders": len(reminders.writes), "notes": len(apple_notes._TEST_NOTES_ROWS or ()), "drafts": len(drafts)}
                        assert made == {kind: turn.get(kind, 0) for kind in made}, (made, reply)
                        if now := gate.get_pending(chat_id):
                            mark_confirm_delivered_after_send(gate, chat_id, now.action_id, user_id=chat_id, sent_text=reply)
                    if pending := gate.get_pending(chat_id):  # repeats share one approval store
                        await chat(f"no:{pending.action_id}", settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
            finally:
                meeting_notes._SESSIONS.clear()
                apple_reminders.set_apple_reminders_backend_for_tests(None)
                apple_notes.set_apple_notes_fixture_for_tests(None)
                runtime.set_mail_backend_for_tests(None)
        if os.environ.get("HEARTH_EVAL_HERMETIC_ONLY"):
            assert not recorded, "Unused recorded answers"

    try:
        yield replay
    finally:
        reload_settings()
