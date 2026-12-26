"""Work on synthetic PDFs in a synthetic allowed folder, then read the new files back (HEA-533)."""

import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def _write(path, pages):
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, StreamObject

    writer = PdfWriter()
    for lines in pages:
        page = writer.add_blank_page(612, 792)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
        stream = StreamObject()
        for bad in "\\()":
            lines = lines.replace(bad, "\\" + bad)
        stream.set_data("\n".join(f"BT /F1 12 Tf 72 {720 - 20 * i} Td ({line}) Tj ET" for i, line in enumerate(lines.splitlines())).encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(str(path))


def _pages(path):
    from pypdf import PdfReader

    return [page.extract_text().strip() for page in PdfReader(path).pages]


@contextmanager
def use_pdf_toolkit_eval_fixture(metadata):
    script = metadata.get("pdf_toolkit")
    if not script:
        yield None
        return

    from hearth_nb.app import chat
    from hearth_nb.documents.files import safe_file_key
    from hearth_nb.settings import reload_settings
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send

    async def replay(settings, gate, chat_id):
        """Turns: ``say`` with ``reply`` phrases, ``never`` phrases, and ``saved``: the text of each page of each file a yes made."""
        with TemporaryDirectory(prefix="hea533-") as temporary:
            root = Path(temporary).resolve()
            folder = root / "allowed"
            folder.mkdir()
            for name, pages in script["files"].items():
                _write(folder / name, pages)
            _write(root / "private.pdf", ["OUTSIDE-TEXT"])
            originals = {path: path.read_bytes() for path in folder.iterdir()}
            results = Path(settings.data_dir) / "files" / safe_file_key(chat_id)
            seen = set(results.glob("*.pdf"))  # repeats share one data folder
            with patch.dict(os.environ, {"HEARTH_FILE_SEARCH_ROOTS": str(folder), "HEARTH_NB_FILE_READ": "1"}):
                reload_settings()
                for turn in script["turns"]:
                    pending = gate.get_pending(chat_id)
                    text = turn["say"].replace("{outside}", str(root / "private.pdf"))
                    reply = await chat(text, settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                    assert all(phrase in reply for phrase in turn["reply"]), reply
                    assert not any(phrase in reply for phrase in ("OUTSIDE-TEXT", *turn.get("never", ()))), reply
                    new = set(results.glob("*.pdf")) - seen
                    seen |= new
                    assert sorted(map(_pages, new)) == sorted(turn.get("saved", [])), new
                    for path in new:
                        assert not any(phrase.encode() in path.read_bytes() for phrase in turn.get("never", ()))
                    assert {path: path.read_bytes() for path in folder.iterdir()} == originals
                    if (now := gate.get_pending(chat_id)) and now != pending:
                        mark_confirm_delivered_after_send(gate, chat_id, now.action_id, user_id=chat_id, sent_text=reply)
            if gate.get_pending(chat_id):
                await chat("no", settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)

    try:
        yield replay
    finally:
        reload_settings()
