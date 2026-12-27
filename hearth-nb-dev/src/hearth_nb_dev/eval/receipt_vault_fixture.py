"""Send made-up receipts through chat on a fixed day, and check the saved purchases and their files (HEA-540)."""

import os
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


@contextmanager
def use_receipt_vault_eval_fixture(metadata):
    script = metadata.get("receipt_vault")
    if not script:
        yield None
        return

    from PIL import Image

    from hearth_nb import receipt_vault
    from hearth_nb.app import chat
    from hearth_nb.photos.ocr import OcrResult
    from hearth_nb.photos.pipeline import deliver_inbound_photo_turn
    from hearth_nb.settings import reload_settings
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
    from hearth_nb_dev.eval.pdf_toolkit_fixture import _write

    class FakeOcr:
        def __init__(self, text):
            self.text = text

        async def recognize_image(self, path):
            return OcrResult(self.text)

    async def replay(settings, gate, chat_id):
        """Turns: ``say``, or ``photo`` text with a ``caption``; then ``reply`` phrases and ``saved``: [item, day, covered until]. ``{path}`` is the newest saved receipt's file."""
        vault = receipt_vault.Vault(settings.data_dir, chat_id)
        for old in vault.all():  # repeats share one data folder
            vault.delete(old.id)
        with TemporaryDirectory(prefix="hea540-") as temporary:
            root = Path(temporary).resolve()
            folder = root / "allowed"
            folder.mkdir()
            for name, pages in script.get("files", {}).items():
                _write(folder / name, pages)
            env = {"HEARTH_FILE_SEARCH_ROOTS": str(folder), "HEARTH_NB_FILE_READ": "1", "HEARTH_NB_PHOTOS_ENABLED": "1"}
            with patch.dict(os.environ, env), patch.object(receipt_vault, "_today", lambda: date.fromisoformat(script["today"])):
                reload_settings()
                saved = []
                for turn in script["turns"]:
                    pending = gate.get_pending(chat_id)
                    if "photo" in turn:
                        photo = root / "photo.jpg"
                        Image.new("RGB", (40, 60), "white").save(photo)
                        reply = await deliver_inbound_photo_turn(settings, chat_id, turn["caption"], download_path=photo, declared_bytes=None, ocr_backend=FakeOcr(turn["photo"]))
                        photo.unlink()
                    else:
                        reply = await chat(turn["say"], settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                    now, saved = vault.all(), turn.get("saved", saved)  # nothing may change without the turn saying so
                    assert [[one.item, one.bought_on.isoformat(), one.covered_until.isoformat() if one.covered_until else ""] for one in now] == saved, (turn, reply)
                    assert all(Path(one.path).is_file() for one in now), now
                    phrases = [phrase.replace("{path}", now[0].path if now else "").replace("{folder}", str(folder)) for phrase in turn["reply"]]
                    assert all(phrase in reply for phrase in phrases), reply
                    assert not any(phrase in reply for phrase in turn.get("not", [])), reply
                    if (asked := gate.get_pending(chat_id)) and asked != pending:
                        mark_confirm_delivered_after_send(gate, chat_id, asked.action_id, user_id=chat_id, sent_text=reply)
            if gate.get_pending(chat_id):
                await chat("no", settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)

    try:
        yield replay
    finally:
        reload_settings()
