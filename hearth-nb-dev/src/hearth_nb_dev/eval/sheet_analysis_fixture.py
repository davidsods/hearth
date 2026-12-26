"""Ask about synthetic spreadsheets in a synthetic allowed folder, then check replies and saved files (HEA-531).

CI replays the recorded plans. With a real model (no ``HEARTH_EVAL_HERMETIC_ONLY``) the model writes the plans itself.
"""

import os
from collections import deque
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

_BASE = {"about_the_file": True, "calculate": "sum", "column": "", "group_by": "", "group_as": "value", "conditions": [],
         "change_between_periods": False, "top": 0}


def _write(path, content):
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
        return
    from openpyxl import Workbook

    book = Workbook()
    book.remove(book.active)
    for title, rows in content.items():
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(row)
    book.save(path)


@contextmanager
def use_sheet_analysis_eval_fixture(metadata):
    script = metadata.get("sheet_analysis")
    if not script:
        yield None
        return

    from hearth_nb import sheet_analysis
    from hearth_nb.app import chat
    from hearth_nb.documents.files import safe_file_key
    from hearth_nb.settings import reload_settings
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send

    recorded = bool(os.environ.get("HEARTH_EVAL_HERMETIC_ONLY"))
    plans = deque()

    async def respond(settings, *, model_cls, **kwargs):
        return model_cls.model_validate({**_BASE, **plans.popleft()})

    async def replay(settings, gate, chat_id):
        """Turns: ``say`` with ``reply`` phrases, ``never`` phrases, recorded ``plans``, and the ``saved`` CSV text once a yes wrote one."""
        with TemporaryDirectory(prefix="hea531-") as temporary:
            root = Path(temporary).resolve()
            folder = root / "allowed"
            folder.mkdir()
            for name, content in script["files"].items():
                _write(folder / name, content)
            (root / "private.csv").write_text("Item,Amount\nHidden,987654\n", encoding="utf-8")
            exports = Path(settings.data_dir) / "files" / safe_file_key(chat_id)
            before = set(exports.glob("*.csv"))  # repeats share one data folder
            env = {"HEARTH_FILE_SEARCH_ROOTS": str(folder), "HEARTH_NB_FILE_READ": "1", "HEARTH_USER_TIMEZONE": "America/New_York"}
            with patch.dict(os.environ, env):
                reload_settings()
                for turn in script["turns"]:
                    plans.extend(turn.get("plans", ()) if recorded else ())
                    pending = gate.get_pending(chat_id)
                    text = turn["say"].replace("{outside}", str(root / "private.csv"))
                    reply = await chat(text, settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                    assert all(phrase in reply for phrase in turn["reply"]), reply
                    assert not any(phrase in reply for phrase in ("987654", *turn.get("never", ()))), reply
                    assert not plans, "Unused recorded plans"
                    new = set(exports.glob("*.csv")) - before
                    assert [path.read_text(encoding="utf-8") for path in new] == ([turn["saved"]] if "saved" in turn else []), new
                    if (now := gate.get_pending(chat_id)) and now != pending:
                        mark_confirm_delivered_after_send(gate, chat_id, now.action_id, user_id=chat_id, sent_text=reply)
            if gate.get_pending(chat_id):
                await chat("no", settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)

    sheet_analysis._SESSIONS.clear()
    try:
        with patch.dict(os.environ, {"HEARTH_NB_DOCUMENT_QA_ENABLED": "1"}), (
                patch("hearth_nb.research_ollama.ollama_json_chat", respond) if recorded else nullcontext()):
            yield replay
    finally:
        sheet_analysis._SESSIONS.clear()
        reload_settings()
